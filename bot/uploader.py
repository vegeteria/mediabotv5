from pyrogram.enums import ParseMode
import asyncio
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from bot.config import logger
from bot.storage_targets import StorageTarget, get_user_target
from bot.teldrive_links import create_teldrive_share_link


class RcloneUploader:

    @staticmethod
    async def upload(
        local_path: Path,
        remote_dir: str,
        message,
        user_id=None,
        user_display=None,
        target: StorageTarget | None = None,
    ) -> str:
        target = target or get_user_target(user_id)
        remote_path = target.build_remote_path(remote_dir)

        logger.info(
            "Starting rclone upload (%s): %s to %s using %s",
            target.key,
            local_path,
            remote_path,
            target.rclone_binary,
        )

        from bot.state import GLOBAL_TASKS
        global_task = None
        task_id = None
        current_asyncio_task = asyncio.current_task()
        for k, v in list(GLOBAL_TASKS.items()):
            if getattr(v, "asyncio_task", None) == current_asyncio_task:
                global_task = v
                task_id = k
                break

        created_fallback_task = False
        if not global_task:
            # Fallback if not found
            from bot.state import GlobalTask
            task_id = str(uuid.uuid4())
            global_task = GlobalTask()
            global_task.asyncio_task = current_asyncio_task
            global_task.chat_id = getattr(message, "chat_id", None) or (message.chat.id if hasattr(message, "chat") else None)
            global_task.user_id = user_id
            global_task.user_display = user_display
            GLOBAL_TASKS[task_id] = global_task
            created_fallback_task = True
        else:
            if not user_id and getattr(global_task, "user_id", None):
                user_id = global_task.user_id
            if (not user_display or user_display == "Unknown") and getattr(global_task, "user_display", None):
                user_display = global_task.user_display

        global_task.message = (
            f"⬆️ <b>Uploading to {target.label}:</b> <code>{local_path.name}</code>\n"
            f"⏳ Starting upload..."
        )

        cmd = [
            target.rclone_binary, "copy", str(local_path), remote_path,
            *target.upload_flags,
        ]

        # Inject SOCKS5 Proxy only for Google Drive (existing Oracle DPI/QoS workaround).
        proxy_url = os.getenv("SOCKS5_PROXY") if target.key == "gdrive" else None
        custom_env = None
        if proxy_url:
            custom_env = os.environ.copy()
            custom_env["HTTP_PROXY"] = proxy_url
            custom_env["HTTPS_PROXY"] = proxy_url

        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=custom_env
        )

        # Give the OS time to flush massive files (e.g. 18GB+ 4K movies) to disk
        # before rclone scans the directory. This prevents rclone from seeing an
        # empty directory and exiting instantly with a false success code.
        await asyncio.sleep(10)

        regex = re.compile(r"Transferred:\s+([\d.]+\s+[KMG]?iB)\s+/\s+([\d.]+\s+[KMG]?iB),\s+(\d+)%,\s+([\d.]+\s+[KMG]?iB/s),\s+ETA\s+(.*)")

        last_update = 0
        last_msg_text = None

        try:
            while True:
                line = await process.stdout.readline()
                if not line:
                    break

                line = line.decode('utf-8', errors='ignore').strip()
                match = regex.search(line)
                if match:
                    transferred = match.group(1)
                    total = match.group(2)
                    percent = int(match.group(3))
                    speed = match.group(4)
                    eta = match.group(5)

                    from bot.config import PROGRESS_UPDATE_DELAY
                    current_time = time.time()
                    if current_time - last_update < PROGRESS_UPDATE_DELAY:
                        continue
                    last_update = current_time

                    filled = int(percent / 10)
                    bar = "█" * filled + "░" * (10 - filled)
                    msg = (
                        f"⬆️ <b>Uploading to {target.label}:</b> <code>{local_path.name}</code>\n"
                        f"<code>[{bar}] {percent}%</code>\n"
                        f"<b>Size:</b> <code>{total}</code> | <b>Done:</b> <code>{transferred}</code>\n"
                        f"<b>Speed:</b> <code>{speed}</code> | <b>ETA:</b> <code>{eta}</code>"
                    )

                    if last_msg_text != msg:
                        last_msg_text = msg
                        global_task.message = msg

            await process.wait()

            if process.returncode != 0:
                raise Exception(f"Rclone upload failed with return code {process.returncode}")
        except asyncio.CancelledError:
            try:
                process.kill()
                await process.wait()
            except OSError:
                pass
            raise
        finally:
            if created_fallback_task:
                from bot.state import GLOBAL_TASKS
                GLOBAL_TASKS.pop(task_id, None)
        return remote_path


def _infer_share_folder(
    target: StorageTarget,
    remote_folder: str,
    local_path: Path,
    explicit_share_folder: str | None = None,
) -> str | None:
    """Determine the uploaded folder to share on Teldrive.

    Rules:
      Movies -> Movies/<Movie>
      Series -> Series/<Series> (so all seasons stay reachable)
      Songs  -> folder containing the song file (Songs/<Artist>/<Album>)
    """
    if target.key != "teldrive":
        return None
    if explicit_share_folder:
        return str(explicit_share_folder).strip("/")

    folder = str(remote_folder or "").strip("/")
    parts = [p for p in folder.split("/") if p]
    if not parts:
        return None

    category = parts[0]
    cat_lower = category.lower()

    if cat_lower == "movies":
        if len(parts) >= 2:
            return f"{category}/{parts[1]}"
        if local_path.is_dir():
            dirs = [p for p in local_path.iterdir() if p.is_dir()]
            if len(dirs) == 1:
                return f"{category}/{dirs[0].name}"
        return folder

    if cat_lower == "series":
        if len(parts) >= 2:
            return f"{category}/{parts[1]}"
        # e.g. moviebox uploads a UUID wrapper containing the series folder into "Series"
        if local_path.is_dir():
            dirs = [p for p in local_path.iterdir() if p.is_dir()]
            if len(dirs) == 1:
                return f"{category}/{dirs[0].name}"
        return folder

    if cat_lower == "songs":
        if len(parts) >= 2:
            return folder
        # organized_dir/<Artist>/<Album>/files -> share Songs/<Artist>/<Album>
        if local_path.is_dir():
            files = sorted(p for p in local_path.rglob("*") if p.is_file())
            if files:
                try:
                    rel_parent = files[0].parent.relative_to(local_path)
                    if str(rel_parent) not in (".", ""):
                        return f"{category}/{rel_parent.as_posix()}"
                except ValueError:
                    pass
        return folder

    return folder


async def build_upload_keyboard(
    target: StorageTarget,
    final_remote_path: str,
    share_folder: str | None = None,
    is_file: bool = False,
):
    """Build completion message buttons for the selected storage target."""
    from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

    kb = []

    if target.key == "teldrive":
        if target.teldrive_share_links and share_folder:
            share_url = await create_teldrive_share_link(target, share_folder)
            if share_url:
                kb.append([InlineKeyboardButton("📡 Teldrive Link", url=share_url)])
        return InlineKeyboardMarkup(kb) if kb else None

    remote_path_no_drive = final_remote_path.split(":", 1)[-1].strip("/")

    if target.cloud_link_base:
        cloud_url = f"{target.cloud_link_base.rstrip('/')}/{quote(remote_path_no_drive)}"
        if not is_file and not cloud_url.endswith("/"):
            cloud_url += "/"
        kb.append([InlineKeyboardButton("☁️ Cloud Link", url=cloud_url)])

    if target.index_url:
        index_url = target.index_url if target.index_url.endswith("/") else f"{target.index_url}/"
        path_query = quote(remote_path_no_drive)
        if not is_file and not path_query.endswith("/"):
            path_query += "/"
        kb.append([InlineKeyboardButton("⚡ Index Link", url=f"{index_url}{path_query}")])

    return InlineKeyboardMarkup(kb) if kb else None


async def perform_autorclone(
    local_path: Path,
    remote_folder: str,
    message,
    user_id=None,
    user_display="Unknown",
    silent=False,
    target: StorageTarget | None = None,
    share_folder: str | None = None,
) -> str:
    target = target or get_user_target(user_id)

    try:
        remote_path = await RcloneUploader.upload(
            local_path,
            remote_folder,
            message,
            user_id=user_id,
            user_display=user_display,
            target=target,
        )
    except asyncio.CancelledError:
        try:
            if local_path.is_file():
                local_path.unlink(missing_ok=True)
            elif local_path.is_dir():
                shutil.rmtree(local_path, ignore_errors=True)
        except Exception:
            pass
        if not silent:
            await message.edit_text("🚫 Upload cancelled.")
        raise
    except Exception as e:
        if not silent:
            await message.edit_text(f"❌ Rclone upload failed: {e}")
        return "", None

    # Capture local path info and compute the share target before deleting local files.
    local_is_file = local_path.is_file()
    teldrive_share_folder = None
    if target.key == "teldrive" and not silent:
        teldrive_share_folder = _infer_share_folder(target, remote_folder, local_path, share_folder)

    # Determine the exact remote path for the uploaded item
    is_uuid_wrapper = local_path.is_dir() and len(local_path.name) == 8 and local_path.name.isalnum()
    if is_uuid_wrapper:
        contents = list(local_path.iterdir())
        if len(contents) == 1 and contents[0].is_dir():
            # e.g. /mbseries creates a subfolder inside the uuid wrapper
            uploaded_name = contents[0].name
            final_remote_path = f"{remote_path}/{uploaded_name}"
        else:
            # e.g. /mbmovie dumps files directly, and remote_folder is already Movies/Folder
            final_remote_path = remote_path
    elif local_is_file:
        final_remote_path = f"{remote_path}/{local_path.name}"
    else:
        final_remote_path = remote_path

    try:
        if local_is_file:
            local_path.unlink(missing_ok=True)
        elif local_path.is_dir():
            shutil.rmtree(local_path, ignore_errors=True)
    except Exception as e:
        logger.error(f"Failed to delete local path {local_path}: {e}")

    final_bot_msg = None
    if not silent:
        reply_markup = await build_upload_keyboard(
            target,
            final_remote_path,
            share_folder=teldrive_share_folder,
            is_file=local_is_file,
        )

        final_msg = (
            f"✅ **Process Complete!**\n\n"
            f"📁 **Item:** `{final_remote_path.split('/')[-1]}`\n"
            f"🗄 **Destination:** {target.label}\n"
            f"📍 **Remote:** `{final_remote_path}`"
        )

        if user_id:
            try:
                final_bot_msg = await message._client.send_message(
                    chat_id=user_id,
                    text=final_msg,
                    parse_mode=ParseMode.MARKDOWN,
                    reply_markup=reply_markup
                )
            except Exception:
                pass

        from bot.config import GLOBAL_DASHBOARD_GROUPS
        group_msg = f"🎉 **Upload Complete for {user_display}!**\n\n" + final_msg.replace("✅ **Process Complete!**\n\n", "")

        for group_id in GLOBAL_DASHBOARD_GROUPS:
            try:
                await message._client.send_message(
                    chat_id=group_id,
                    text=group_msg,
                    parse_mode=ParseMode.MARKDOWN,
                    reply_markup=reply_markup
                )
            except Exception:
                pass

        try:
            await message.delete()
        except Exception:
            pass

    return remote_path, final_bot_msg
