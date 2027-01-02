from pyrogram.enums import ParseMode
import asyncio
"""
Small, reusable utility functions.
"""

import mimetypes
import os
import re
import subprocess
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import aiohttp

from bot.config import BASE_SERIES, JELLYFIN_API_KEY, VIDEO_EXTENSIONS, logger


# ── URL validation ───────────────────────────────────────────────────────────

def validate_url(url: str) -> bool:
    """Validate URL format."""
    try:
        result = urlparse(url)
        return all([result.scheme in ("http", "https"), result.netloc])
    except Exception:
        return False


# ── Jellyfin & Rclone VFS integration ────────────────────────────────────────

_refresh_lock = asyncio.Lock()
_last_scan_end_time = 0.0

async def _safe_edit(msg, text: str):
    """Safely edit a telegram message with markdown, ignoring transient errors."""
    if not msg:
        return
    try:
        await msg.edit_text(text, parse_mode=ParseMode.MARKDOWN)
    except Exception as e:
        logger.debug(f"Could not edit status message: {e}")

async def _refresh_rclone_vfs(target_dir: Optional[str] = None, recursive: str = "true", target=None) -> tuple[bool, str]:
    """Synchronously refreshes a target's Rclone VFS cache with parent/category fallbacks."""
    from bot.storage_targets import get_default_target

    target = target or get_default_target()
    rc_url = target.rc_url
    base_dir = (target.remote_base or "").strip("/")

    if target_dir:
        dir_path = f"{base_dir}/{str(target_dir).strip('/')}" if base_dir else str(target_dir).strip("/")
    else:
        dir_path = base_dir

    timeout = aiohttp.ClientTimeout(total=60)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async def _post_refresh(refresh_dir: str, rec: str):
                payload = {
                    "dir": refresh_dir,
                    "recursive": rec,
                    "_async": "false"
                }
                logger.info(
                    "Sending VFS refresh to Rclone RC (%s, %s)... dir='%s', recursive=%s",
                    target.key, rc_url, refresh_dir, rec,
                )
                async with session.post(f"{rc_url}/vfs/refresh", json=payload) as resp:
                    if resp.status == 200:
                        return True, await resp.json()
                    err = await resp.text()
                    logger.warning("Rclone RC (%s) returned HTTP %s: %s", target.key, resp.status, err)
                    return False, f"HTTP {resp.status}"

            ok, data_or_err = await _post_refresh(dir_path, recursive)
            data = data_or_err if ok else {}
            result = data.get("result", {}) if isinstance(data, dict) else {}
            has_not_found = (not ok) or any("file does not exist" in str(v).lower() for v in result.values())

            if has_not_found:
                if dir_path:
                    top_category = dir_path.split("/")[0]
                    if top_category and top_category != dir_path:
                        logger.warning(
                            "Rclone VFS returned 'file does not exist' for '%s'. "
                            "Fallback refreshing top-level category '%s'...",
                            dir_path, top_category,
                        )
                        fb_ok, fb_data = await _post_refresh(top_category, "true")
                        if fb_ok:
                            logger.info("Top-level category '%s' refreshed successfully in Rclone VFS.", top_category)
                            return True, "Refreshed parent category"
                        return False, "Fallback failed"
                    if not ok:
                        return False, data_or_err
                    logger.warning("Rclone VFS returned 'file does not exist' for '%s'.", dir_path)
                    return False, "file does not exist"
                else:
                    # Root refresh is unsupported on Teldrive; refresh the known top-level categories.
                    refreshed_any = False
                    for category in ("Movies", "Series", "Songs"):
                        cat_path = f"{base_dir}/{category}" if base_dir else category
                        cat_ok, cat_data = await _post_refresh(cat_path, "true")
                        if cat_ok:
                            cat_result = (cat_data or {}).get("result", {}) if isinstance(cat_data, dict) else {}
                            cat_missing = any("file does not exist" in str(v).lower() for v in cat_result.values())
                            if not cat_missing:
                                refreshed_any = True
                    if refreshed_any:
                        logger.info("Rclone VFS categories refreshed successfully for '%s'.", target.key)
                        return True, "Cache updated"
                    return False, "file does not exist"

            logger.info("Rclone VFS cache refreshed successfully for '%s' (%s).", target.key, dir_path)
            return True, "Cache updated"
    except Exception as e:
        logger.error("Could not reach Rclone RC at %s (%s): %s", rc_url, target.key, e)
        return False, f"Unreachable ({e})"

def _get_jellyfin_connection() -> tuple[str, str]:
    """Return configured Jellyfin URL and API key."""
    import os
    from bot.config import JELLYFIN_URL, JELLYFIN_API_KEY

    jf_url = (JELLYFIN_URL or os.getenv("JELLYFIN_URL", "http://localhost:8096")).rstrip("/")
    api_key = JELLYFIN_API_KEY or os.getenv("JELLYFIN_API_KEY", "")
    return jf_url, api_key


def _jellyfin_headers(api_key: str) -> dict:
    return {
        'Authorization': f'MediaBrowser Token="{api_key}", Client="MediaBot", Device="Script", DeviceId="Bot123", Version="5.1.0"'
    }


async def _get_jellyfin_user_id(session, jf_url: str, headers: dict) -> Optional[str]:
    """Return an admin user id for Jellyfin 12+ /Items queries.

    Jellyfin 12 can return BoxSet collections in place of items that belong to
    collections when /Items is queried without a userId. Passing a user keeps
    path signatures accurate for movies/series inside collections.
    """
    try:
        async with session.get(f"{jf_url}/Users", headers=headers) as resp:
            if resp.status != 200:
                return None
            users = await resp.json()
        for user in users or []:
            if (user.get("Policy") or {}).get("IsAdministrator"):
                return user.get("Id")
        if users:
            return users[0].get("Id")
    except Exception as e:
        logger.debug("Could not resolve Jellyfin user id: %s", e)
    return None


def _targeted_jellyfin_scope(target_dir: Optional[str]) -> Optional[str]:
    """Return the targeted Jellyfin scope ('movies'/'shows') for upload paths."""
    rel = str(target_dir or "").strip().strip("/")
    if not rel:
        return None
    first = rel.split("/", 1)[0].strip().lower()
    if first == "movies":
        return "movies"
    if first == "series":
        return "shows"
    return None


def _jellyfin_target_path(target, target_dir: Optional[str]) -> Optional[str]:
    """Build the absolute mount path as seen by Jellyfin (and MediaBot)."""
    rel = str(target_dir or "").strip().strip("/")
    if not rel:
        return None
    parts = [p for p in rel.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    root = str(target.mount_root()).replace("\\", "/").rstrip("/")
    if not root:
        return None
    return f"{root}/{'/'.join(parts)}"


def _path_is_within(path: Optional[str], root: str) -> bool:
    normalized_path = str(path or "").replace("\\", "/").rstrip("/")
    normalized_root = str(root or "").replace("\\", "/").rstrip("/")
    if not normalized_path or not normalized_root:
        return False
    return normalized_path == normalized_root or normalized_path.startswith(normalized_root + "/")


async def _jellyfin_match_library(session, jf_url: str, headers: dict, abs_path: str, scope: str) -> tuple[Optional[dict], Optional[str]]:
    expected_type = "movies" if scope == "movies" else "tvshows"
    async with session.get(f"{jf_url}/Library/VirtualFolders", headers=headers) as resp:
        if resp.status != 200:
            err = await resp.text()
            return None, f"VirtualFolders HTTP {resp.status}: {err[:200]}"
        libraries = await resp.json()

    matches = []
    for library in libraries or []:
        if str(library.get("CollectionType") or "").lower() != expected_type:
            continue
        for location in library.get("Locations") or []:
            location_norm = str(location).replace("\\", "/").rstrip("/")
            if _path_is_within(abs_path, location_norm):
                matches.append((len(location_norm), library))

    if not matches:
        return None, f"path is not inside a Jellyfin {expected_type} library"
    matches.sort(key=lambda item: item[0], reverse=True)
    return matches[0][1], None


async def _fetch_jellyfin_path_signature(session, jf_url: str, headers: dict, scope: str, abs_path: str, user_id: Optional[str] = None) -> Optional[tuple]:
    """Return a lightweight signature of Jellyfin items under abs_path."""
    item_types = "Movie" if scope == "movies" else "Series,Season,Episode"
    params = {
        "Recursive": "true",
        "IncludeItemTypes": item_types,
        "Fields": "Path,DateCreated,MediaSources",
        "EnableImages": "false",
        "EnableUserData": "false",
    }
    if user_id:
        params["userId"] = user_id
    async with session.get(f"{jf_url}/Items", params=params, headers=headers) as resp:
        if resp.status != 200:
            return None
        data = await resp.json()

    rows = []
    for item in data.get("Items", []) or []:
        item_path = item.get("Path")
        if _path_is_within(item_path, abs_path):
            sources = tuple(sorted(
                (str(source.get("Path") or ""), str(source.get("Size") or ""))
                for source in (item.get("MediaSources") or [])
            ))
            rows.append((str(item_path), str(item.get("DateCreated") or ""), sources))
    return tuple(sorted(rows))


async def _get_jellyfin_library_monitor_delay(session, jf_url: str, headers: dict, default: float = 60.0) -> float:
    try:
        async with session.get(f"{jf_url}/System/Configuration", headers=headers) as resp:
            if resp.status == 200:
                data = await resp.json()
                delay = data.get("LibraryMonitorDelay")
                if isinstance(delay, (int, float)) and delay >= 0:
                    return float(delay)
    except Exception as e:
        logger.debug("Could not read Jellyfin LibraryMonitorDelay: %s", e)
    return default


async def _trigger_jellyfin_path_scan(
    scope: str,
    abs_path: str,
    status_msg=None,
    step_prefix: str = "[2/3]",
    monitor_delay: Optional[float] = None,
    confirm_timeout: float = 60.0,
) -> tuple[bool, str]:
    """Ask Jellyfin to refresh only one Movies/Shows path via Library/Media/Updated.

    Returns (False, reason) if the caller should fall back to the global scan.
    Jellyfin's FileRefresher debounces Library/Media/Updated requests using
    LibraryMonitorDelay, then refreshes the nearest existing item.
    """
    import time

    jf_url, api_key = _get_jellyfin_connection()
    if not api_key:
        logger.warning("JELLYFIN_API_KEY is not configured; cannot send targeted Jellyfin scan.")
        return False, "API key not set"

    if not Path(abs_path).exists():
        logger.warning("Targeted Jellyfin path is not visible on mount: %s", abs_path)
        return False, "Targeted path not visible"

    headers = _jellyfin_headers(api_key)
    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            library, lib_err = await _jellyfin_match_library(session, jf_url, headers, abs_path, scope)
            if not library:
                logger.info("Skipping targeted Jellyfin refresh for %s: %s", abs_path, lib_err)
                return False, lib_err or "No matching Jellyfin library"

            user_id = await _get_jellyfin_user_id(session, jf_url, headers)
            baseline = None
            try:
                baseline = await _fetch_jellyfin_path_signature(session, jf_url, headers, scope, abs_path, user_id=user_id)
            except Exception as e:
                logger.debug("Could not snapshot Jellyfin items before targeted refresh for %s: %s", abs_path, e)

            if monitor_delay is None:
                monitor_delay = await _get_jellyfin_library_monitor_delay(session, jf_url, headers)

            payload = {
                "Updates": [
                    {"Path": abs_path, "UpdateType": "Created"}
                ]
            }
            logger.info("Sending targeted Jellyfin path update (%s): %s", scope, abs_path)
            async with session.post(f"{jf_url}/Library/Media/Updated", headers=headers, json=payload) as response:
                if response.status not in (200, 204):
                    err = await response.text()
                    logger.warning(
                        "Jellyfin /Library/Media/Updated returned HTTP %s for %s: %s",
                        response.status, abs_path, err[:500],
                    )
                    return False, f"HTTP {response.status}"

            wait_seconds = max(0.0, min(float(monitor_delay), 300.0)) + 1.0
            logger.info(
                "Jellyfin targeted path update queued for %s; waiting %.0fs monitor delay before confirming refresh.",
                abs_path, wait_seconds,
            )
            await asyncio.sleep(wait_seconds)

            if baseline is None:
                return True, "Scan requested"

            deadline = time.monotonic() + max(0.0, float(confirm_timeout))
            while True:
                try:
                    current = await _fetch_jellyfin_path_signature(session, jf_url, headers, scope, abs_path, user_id=user_id)
                except Exception as e:
                    logger.debug("Could not poll Jellyfin targeted refresh for %s: %s", abs_path, e)
                    current = None

                if current is not None and current != baseline:
                    logger.info("Jellyfin targeted refresh confirmed for %s (%s).", scope, abs_path)
                    return True, "Scan completed"

                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(2)

            logger.info(
                "Jellyfin targeted refresh requested for %s (%s); no item change seen within %.0fs confirmation window.",
                scope, abs_path, confirm_timeout,
            )
            return True, "Scan requested"
    except Exception as e:
        logger.error("Targeted Jellyfin refresh failed for %s: %s", abs_path, e)
        return False, str(e)


async def _trigger_jellyfin_scan(status_msg=None, step_prefix: str = "[2/3]") -> tuple[bool, str]:
    """Triggers Jellyfin library scan and actively monitors ScheduledTasks until completed."""
    import time

    jf_url, api_key = _get_jellyfin_connection()

    if not api_key:
        logger.warning("JELLYFIN_API_KEY is not configured; skipping Jellyfin library scan.")
        return False, "API key not set"

    headers = _jellyfin_headers(api_key)

    initial_start = ""
    already_running = False
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # 1. Inspect current task execution state/time
            try:
                async with session.get(f"{jf_url}/ScheduledTasks", headers=headers) as resp:
                    if resp.status == 200:
                        tasks = await resp.json()
                        task = next((t for t in tasks if t.get("Key") == "RefreshLibrary"), None)
                        if task:
                            initial_start = task.get("LastExecutionResult", {}).get("StartTimeUtc", "")
                            already_running = task.get("State") == "Running"
            except Exception as e:
                logger.debug(f"Could not fetch initial Jellyfin task state: {e}")

            # 2. Trigger scan unless one is already running
            if already_running:
                logger.info("Jellyfin media library scan already running; monitoring existing scan...")
            else:
                url = f"{jf_url}/Library/Refresh"
                logger.info("Invoking Jellyfin global library refresh...")
                async with session.post(url, headers=headers) as response:
                    if response.status not in (200, 204):
                        err = await response.text()
                        logger.warning(f"Jellyfin /Library/Refresh returned status {response.status}: {err}")
                        return False, f"HTTP {response.status}"

            # 3. Poll ScheduledTasks until scan officially finishes
            poll_attempts = 0
            has_started = already_running
            last_edit_time = 0.0

            while poll_attempts < 90: # max ~180 seconds
                await asyncio.sleep(2)
                poll_attempts += 1
                try:
                    async with session.get(f"{jf_url}/ScheduledTasks", headers=headers) as resp:
                        if resp.status == 200:
                            tasks = await resp.json()
                            task = next((t for t in tasks if t.get("Key") == "RefreshLibrary"), None)
                            if not task:
                                break
                            state = task.get("State")
                            cur_start = task.get("LastExecutionResult", {}).get("StartTimeUtc", "")
                            progress = task.get("CurrentProgressPercentage")

                            if state == "Running":
                                has_started = True
                                now = time.time()
                                if progress is not None and (now - last_edit_time > 3.0):
                                    last_edit_time = now
                                    pct = int(progress)
                                    if status_msg:
                                        await _safe_edit(status_msg, f"⏳ **{step_prefix} Scanning Jellyfin media library...** ({pct}%)")
                            elif state == "Idle":
                                if has_started or cur_start != initial_start or poll_attempts >= 3:
                                    logger.info("Jellyfin media library scan completed successfully.")
                                    return True, "Scan completed"
                except Exception as e:
                    logger.warning(f"Polling Jellyfin tasks encountered error: {e}")

            return True, "Scan finished"
    except Exception as e:
        logger.error(f"Failed to communicate with Jellyfin: {e}")
        return False, str(e)

async def _run_tv_auto_merger() -> tuple[bool, str]:
    """Runs auto_merger.py using current python executable and returns summary."""
    import sys
    try:
        logger.info("Spawning auto_merger.py for TV series...")
        process = await asyncio.create_subprocess_exec(
            sys.executable, "auto_merger.py",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await process.communicate()
        if process.returncode == 0:
            out_str = stdout.decode("utf-8", errors="ignore")
            logger.info(f"Auto-merger finished successfully:\n{out_str}")
            m = re.search(r"Merged (\d+) total groups", out_str)
            if m:
                count = int(m.group(1))
                if count > 0:
                    return True, f"Merged {count} duplicate episode group(s)"
                else:
                    return True, "All episodes up to date"
            return True, "Completed"
        else:
            err_str = stderr.decode("utf-8", errors="ignore")
            logger.error(f"Auto-merger failed with code {process.returncode}:\n{err_str}")
            return False, f"Failed (exit code {process.returncode})"
    except Exception as e:
        logger.error(f"Could not execute auto_merger.py: {e}")
        return False, str(e)

_background_scan_tasks: set = set()


async def refresh_jellyfin(
    telegram_msg=None,
    target_dir=None,
    recursive="true",
    target=None,
    user_id=None,
    scan: bool = True,
):
    """Refresh Rclone VFS cache and trigger/monitor a Jellyfin library scan.

    - Target-specific refreshes pass ``target`` (or ``user_id``) and a ``target_dir``.
    - Manual refreshes pass neither, refresh both mounts, and wait for the scan.
    - Upload-triggered refreshes run the (slow) Jellyfin scan in the background so
      the upload task leaves the dashboard immediately after the VFS refresh.
    - ``scan=False`` performs only the fast VFS cache refresh.
    """
    import time
    global _last_scan_end_time, _refresh_lock
    from bot.storage_targets import get_all_targets, get_default_target, get_user_target
    from bot.state import set_current_task_message

    start_time = time.time()
    is_manual = (target_dir is None)
    rel_target_dir = str(target_dir).strip().strip("/") if target_dir else ""
    target_str = rel_target_dir.lower()
    is_tv_or_global = is_manual or target_str.startswith("series") or ("series" in target_str)
    total_steps = 3 if is_tv_or_global else 2

    if target is not None:
        targets_to_refresh = [target]
    elif is_manual:
        targets_to_refresh = list(get_all_targets())
    elif user_id is not None:
        targets_to_refresh = [get_user_target(user_id)]
    else:
        targets_to_refresh = [get_default_target()]

    targeted_scope = None
    targeted_path = None
    if not is_manual and scan and len(targets_to_refresh) == 1:
        scope = _targeted_jellyfin_scope(rel_target_dir)
        if scope:
            candidate_path = _jellyfin_target_path(targets_to_refresh[0], rel_target_dir)
            if candidate_path:
                targeted_scope = scope
                targeted_path = candidate_path
    is_targeted = targeted_scope is not None and targeted_path is not None

    # 1. Determine status message handling
    status_msg = None
    if telegram_msg:
        try:
            msg_text = getattr(telegram_msg, "text", "") or ""
            if "Triggering media library refresh" in msg_text:
                status_msg = telegram_msg
                await _safe_edit(status_msg, f"⏳ **[1/{total_steps}] Syncing filesystem cache (Rclone VFS)...**")
            else:
                status_msg = await telegram_msg.reply_text(
                    f"⏳ **[1/{total_steps}] Syncing filesystem cache (Rclone VFS)...**",
                    parse_mode=ParseMode.MARKDOWN
                )
        except Exception as e:
            logger.debug(f"Could not initialize status message: {e}")

    # 2. Step 1: Synchronous Rclone VFS Cache Refresh (one or both mounts)
    label_text = ", ".join(t.label for t in targets_to_refresh)
    set_current_task_message(f"🔄 Refreshing {label_text} file cache...")
    rc_failures = []
    for t in targets_to_refresh:
        rc_ok, rc_info = await _refresh_rclone_vfs(target_dir=target_dir, recursive=recursive, target=t)
        if not rc_ok:
            rc_failures.append((t.label, rc_info))
    vfs_done_time = time.time()

    if not scan:
        logger.info("VFS-only refresh completed for %s", label_text)
        return

    # 3. Step 2 & Step 3: Jellyfin Library Scan & TV Auto-Merger under concurrency lock
    if status_msg:
        if is_targeted:
            scope_label = "Movies" if targeted_scope == "movies" else "Shows"
            await _safe_edit(status_msg, f"⏳ **[2/{total_steps}] Scanning Jellyfin {scope_label} (targeted)...**")
        else:
            await _safe_edit(status_msg, f"⏳ **[2/{total_steps}] Scanning Jellyfin media library...**")

    async def _finalize_status(jf_ok, jf_info, merger_summary):
        elapsed = round(time.time() - start_time, 1)
        lines = [
            "✅ **Media library refreshed & synced!**",
            f"⏱️ Completed in **{elapsed}s**"
        ]
        for label, info in rc_failures:
            lines.append(f"⚠️ **Rclone VFS ({label}):** {info}")
        if not jf_ok:
            lines.append(f"⚠️ **Jellyfin:** {jf_info}")
        elif is_targeted and jf_info == "Scan requested":
            lines.append("ℹ️ **Jellyfin:** Targeted scan requested")
        if merger_summary:
            lines.append(f"🔄 **TV Auto-Merger:** {merger_summary}")

        if status_msg:
            await _safe_edit(status_msg, "\n".join(lines))

    async def _finish_scan():
        global _last_scan_end_time
        jf_ok, jf_info = True, "Scan skipped"
        merger_summary = None
        try:
            async with _refresh_lock:
                # Coalesce: if another scan finished after this VFS refresh, library is already up to date
                if not is_manual and _last_scan_end_time > vfs_done_time:
                    logger.info("Jellyfin library was already scanned after this VFS sync. Skipping redundant scan.")
                    jf_info = "Already up to date"
                    merger_summary = "All episodes up to date" if is_tv_or_global else None
                else:
                    jf_ok, jf_info = await _trigger_jellyfin_scan(
                        status_msg=status_msg, step_prefix=f"[{2}/{total_steps}]"
                    )
                    _last_scan_end_time = time.time()

                    if is_tv_or_global:
                        if status_msg:
                            await _safe_edit(status_msg, f"⏳ **[3/{total_steps}] Grouping duplicate TV episodes...**")
                        merger_ok, merger_summary = await _run_tv_auto_merger()
                    else:
                        merger_summary = None
        except Exception as e:
            logger.exception("Background Jellyfin scan failed: %s", e)
            jf_ok, jf_info = False, str(e)

        await _finalize_status(jf_ok, jf_info, merger_summary)

    async def _finish_targeted_scan():
        global _last_scan_end_time
        jf_ok, jf_info = True, "Scan skipped"
        merger_summary = None
        try:
            jf_ok, jf_info = await _trigger_jellyfin_path_scan(
                scope=targeted_scope,
                abs_path=targeted_path,
                status_msg=status_msg,
                step_prefix=f"[{2}/{total_steps}]",
            )
            if not jf_ok:
                logger.warning(
                    "Targeted Jellyfin %s refresh failed (%s); falling back to global library scan.",
                    targeted_scope, jf_info,
                )
                if status_msg:
                    await _safe_edit(status_msg, f"⏳ **[{2}/{total_steps}] Scanning Jellyfin media library...**")
                async with _refresh_lock:
                    jf_ok, jf_info = await _trigger_jellyfin_scan(
                        status_msg=status_msg, step_prefix=f"[{2}/{total_steps}]"
                    )
                    _last_scan_end_time = time.time()

                    if is_tv_or_global:
                        if status_msg:
                            await _safe_edit(status_msg, f"⏳ **[{3}/{total_steps}] Grouping duplicate TV episodes...**")
                        merger_ok, merger_summary = await _run_tv_auto_merger()
                    else:
                        merger_summary = None
            elif is_tv_or_global:
                if status_msg:
                    await _safe_edit(status_msg, f"⏳ **[{3}/{total_steps}] Grouping duplicate TV episodes...**")
                async with _refresh_lock:
                    merger_ok, merger_summary = await _run_tv_auto_merger()
        except Exception as e:
            logger.exception("Background targeted Jellyfin scan failed: %s", e)
            jf_ok, jf_info = False, str(e)

        await _finalize_status(jf_ok, jf_info, merger_summary)

    if is_manual:
        await _finish_scan()
    elif is_targeted:
        task = asyncio.create_task(_finish_targeted_scan())
        _background_scan_tasks.add(task)
        task.add_done_callback(_background_scan_tasks.discard)
        logger.info(
            "Scheduled targeted Jellyfin %s scan in background for %s; upload task can finish now.",
            targeted_scope, targeted_path,
        )
    else:
        task = asyncio.create_task(_finish_scan())
        _background_scan_tasks.add(task)
        task.add_done_callback(_background_scan_tasks.discard)
        logger.info("Scheduled Jellyfin scan in background; upload task can finish now.")

# ── File extension sniffing ──────────────────────────────────────────────────

def get_file_extension(filepath: Path) -> str:
    """Gets extension from file, or sniffs it with `file` if missing."""
    ext = filepath.suffix
    if not ext:
        try:
            mime_out = subprocess.check_output(
                ["file", "-b", "--mime-type", str(filepath)]
            ).decode().strip()
            if "mp4" in mime_out or "webm" in mime_out or "ogg" in mime_out:
                ext = mimetypes.guess_extension(mime_out) or ".mp4"
            elif "matroska" in mime_out:
                ext = ".mkv"
            elif "avi" in mime_out:
                ext = ".avi"
            elif "zip" in mime_out:
                ext = ".zip"
            else:
                ext = ".mkv"
        except Exception:
            ext = ".mkv"
    return ext


def find_video_files(directory: Path) -> list[Path]:
    """Recursively find video files, matching configured extensions case-insensitively."""
    directory = Path(directory)
    if not directory.exists():
        return []
    exts = {str(ext).lower() for ext in VIDEO_EXTENSIONS}
    return sorted(
        p for p in directory.rglob("*")
        if p.is_file() and p.suffix.lower() in exts
    )


# ── Fuzzy folder matching ────────────────────────────────────────────────────

def clean_folder_name(name: str) -> str:
    """Strips tags like - 1080p, [MB], [Dub], (2020) and non-alphanumeric chars for matching."""
    base_name = re.sub(r"(?i)\s*-\s*(480p|720p|1080p|4k)$", "", name)
    base_name = re.sub(r"\[.*?\]", "", base_name)
    base_name = re.sub(r"\(\d{4}\)", "", base_name)
    return re.sub(r"[\W_]+", "", base_name).lower()


def find_fuzzy_series_folder(series_name: str, target=None) -> str:
    """Case-insensitive match of an existing folder in the selected cloud mount then BASE_SERIES."""
    from bot.storage_targets import get_mount_root
    clean_target = clean_folder_name(series_name)

    cloud_dir = get_mount_root(target) / "Series"
    
    if cloud_dir.exists():
        for item in cloud_dir.iterdir():
            if item.is_dir():
                clean_item = clean_folder_name(item.name)
                if clean_item == clean_target:
                    return item.name

    if BASE_SERIES.exists():
        for item in BASE_SERIES.iterdir():
            if item.is_dir():
                clean_item = clean_folder_name(item.name)
                if clean_item == clean_target:
                    return item.name
    return series_name


def find_fuzzy_season_folder(series_dir: Path, season: int) -> str:
    """Find an existing season folder or return 'Season {season}'."""
    if not series_dir.exists():
        return f"Season {season}"
    for item in series_dir.iterdir():
        if item.is_dir():
            m = re.match(r"^(?:season|s)\s*0?(\d+)$", item.name, re.IGNORECASE)
            if m and int(m.group(1)) == season:
                return item.name
    return f"Season {season}"


def find_fuzzy_movie_folder(movie_name: str, dub: str = None, target=None) -> tuple[bool, list[str]]:
    """Returns (True, list_of_qualities) if movie exists in the selected cloud mount."""
    from bot.storage_targets import get_mount_root
    clean_target = clean_folder_name(movie_name)

    cloud_dir = get_mount_root(target) / "Movies"
    
    if cloud_dir.exists():
        for item in cloud_dir.iterdir():
            if item.is_dir():
                clean_item = clean_folder_name(item.name)
                if clean_item == clean_target:
                    found_qualities = set()
                    dub_found = False
                    
                    for file_item in item.iterdir():
                        if file_item.is_file():
                            # Check dub
                            if dub and f"[{dub}]" in file_item.name:
                                dub_found = True
                            elif not dub:
                                dub_found = True
                                
                            q = extract_quality(file_item.name)
                            if q:
                                found_qualities.add(q)
                                
                    if dub and not dub_found:
                        continue
                        
                    # Fallback to checking the folder name itself (legacy support)
                    if not found_qualities:
                        q = extract_quality(item.name)
                        if q:
                            found_qualities.add(q)
                            
                    return True, list(found_qualities)
    return False, []


def check_episode_exists_in_cloud(series_name: str, season: int, episode: int, quality: str, dub: str = None, target=None) -> bool:
    """Check if specific episode and quality exist in the selected cloud mount."""
    from bot.storage_targets import get_mount_root
    cloud_dir = get_mount_root(target) / "Series"
    
    clean_target = clean_folder_name(series_name)
    series_match = None
    if cloud_dir.exists():
        for item in cloud_dir.iterdir():
            if item.is_dir() and clean_folder_name(item.name) == clean_target:
                if dub and f"[{dub}]" not in item.name:
                    continue
                series_match = item
                break
                
    if not series_match:
        return False
        
    season_name = find_fuzzy_season_folder(series_match, season)
    season_dir = series_match / season_name
    
    if not season_dir.exists():
        return False
        
    for item in season_dir.iterdir():
        if item.is_file():
            # Parse episode
            ep_match = re.search(r"[Ee](\d{1,3})", item.name, re.IGNORECASE)
            if ep_match and int(ep_match.group(1)) == episode:
                # Check quality (inherit from series root folder if file lacks it)
                found_q = extract_quality(item.name) or extract_quality(series_match.name)
                if found_q == quality:
                    return True
    return False


def check_season_exists_in_cloud(series_name: str, season: int, quality: str, dub: str = None, target=None) -> bool:
    """Check if ANY episode of this season exists in requested quality in the selected cloud mount."""
    from bot.storage_targets import get_mount_root
    cloud_dir = get_mount_root(target) / "Series"
    
    clean_target = clean_folder_name(series_name)
    series_match = None
    if cloud_dir.exists():
        for item in cloud_dir.iterdir():
            if item.is_dir() and clean_folder_name(item.name) == clean_target:
                if dub and f"[{dub}]" not in item.name:
                    continue
                series_match = item
                break
                
    if not series_match:
        return False
        
    season_name = find_fuzzy_season_folder(series_match, season)
    season_dir = series_match / season_name
    
    if not season_dir.exists():
        return False
        
    for item in season_dir.iterdir():
        if item.is_file():
            found_q = extract_quality(item.name) or extract_quality(series_match.name)
            if found_q == quality:
                return True
    return False


# ── Filename parsing ─────────────────────────────────────────────────────────

def extract_quality(filename: str) -> Optional[str]:
    """Smartly extract and normalize quality from messy filenames."""
    filename_lower = filename.lower()
    
    # Check for 4K / UHD
    if re.search(r"(?:^|[\s._-])(4k|2160p|2160|uhd)(?:$|[\s._-])", filename_lower):
        return "4k"
    
    # Check for 1080p / FHD
    if re.search(r"(?:^|[\s._-])(1080p|1080i|1080|fhd)(?:$|[\s._-])", filename_lower):
        return "1080p"
        
    # Check for 720p / HD
    if re.search(r"(?:^|[\s._-])(720p|720i|720|hd)(?:$|[\s._-])", filename_lower):
        return "720p"
        
    # Check for 480p / SD
    if re.search(r"(?:^|[\s._-])(480p|480|sd)(?:$|[\s._-])", filename_lower):
        return "480p"
        
    return None

async def detect_quality_with_ffprobe(filepath: str):
    import asyncio, json
    cmd = ["ffprobe", "-v", "error", "-show_streams", "-select_streams", "v:0", "-show_entries", "stream=height", "-of", "json", str(filepath)]
    try:
        process = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        stdout, _ = await process.communicate()
        probe_data = json.loads(stdout.decode('utf-8', errors='replace'))
        for s in probe_data.get("streams", []):
            h = s.get("height", 0)
            if h >= 2160: return "4k"
            elif h >= 1080: return "1080p"
            elif h >= 720: return "720p"
            else: return "480p"
    except Exception:
        pass
    return None

def parse_movie_filename(filename: str) -> str:
    """Extracts base movie title from messy scene release filenames."""
    name = re.sub(r"\.[a-zA-Z0-9]{2,4}$", "", filename)
    match = re.search(r"^(.*?)(?:[\s._-]+(19\d{2}|20\d{2}|480p|720p|1080p|1080i|2160p|4k|bluray|web-dl|hdrip|hdcam)(?:[\s._-]|$))", name, re.IGNORECASE)
    if match:
        name = match.group(1)
    name = re.sub(r"[\._-]", " ", name).strip()
    return name if name else filename

def parse_episode_filename(filename: str) -> Optional[tuple]:
    """
    Parse series name, season, and episode from a filename like
    ``The.Office.S04E05.mkv`` → ("The Office", 4, 5).
    Returns None on failure.
    """
    match = re.search(
        r"^(.*?)(?:[\s._-]+)(?:[Ss](\d{1,2})[\s._-]*[Ee](\d{1,3})|(\d{1,2})x(\d{1,3}))",
        filename,
        re.IGNORECASE,
    )
    if not match:
        return None
    series_name_raw = match.group(1)
    series_name = series_name_raw.replace(".", " ").replace("_", " ").strip()
    s1, e1, s2, e2 = match.groups()[1:]
    season = int(s1) if s1 is not None else int(s2)
    episode = int(e1) if e1 is not None else int(e2)
    quality = extract_quality(filename)
    return series_name, season, episode, quality


def parse_series_archive_filename(filename: str) -> Optional[tuple]:
    """
    Parse series name and season from an archive filename like
    ``Breaking.Bad.S01.zip`` → ("Breaking Bad", 1).
    Returns None on failure.
    """
    name_no_ext = re.sub(
        r"\.(zip|rar|7z|tar(\.[a-z0-9]+)?)$", "", filename, flags=re.IGNORECASE
    )
    match = re.search(
        r"^(.*?)(?:[\s._-]+)(?:[Ss](\d{1,2})|Season[\s._-]*(\d{1,2}))(?:[\s._-]+|$)",
        name_no_ext,
        re.IGNORECASE,
    )
    if match:
        series_name_raw = match.group(1)
        series_name = series_name_raw.replace(".", " ").replace("_", " ").strip()
        s1, s2 = match.groups()[1:]
        season = int(s1) if s1 is not None else int(s2)
        quality = extract_quality(filename)
        return series_name, season, quality
    return None


# ── Movie name heuristic ─────────────────────────────────────────────────────

def is_meaningful_movie_name(filename: str) -> bool:
    """Return True if the filename looks like a real movie title."""
    name = re.sub(r"\.[a-zA-Z0-9]+$", "", filename)
    name_lower = name.lower()

    meaningless_exact = {"download", "video", "movie", "media", "index", "file", "playlist"}
    if name_lower in meaningless_exact:
        return False

    # Random hex hashes
    if re.match(r"^[a-f0-9]{10,}$", name_lower):
        return False

    # Has a year → probably a movie name
    if re.search(r"\b(19\d{2}|20[0-2]\d)\b", name):
        return True

    # Multiple words
    words = [w for w in re.split(r"[\s._-]+", name) if len(w) > 1]
    if len(words) >= 2:
        return True

    return False

def get_clean_movie_name(raw_name: str) -> str:
    """Extracts 'Movie Name (Year)' from a messy release filename."""
    import re
    match = re.search(r"^(.+?)(?:[\. \(]+(19\d{2}|20\d{2})[\.\) ]+)", raw_name)
    if match:
        name = match.group(1).replace(".", " ").strip()
        year = match.group(2)
        return f"{name} ({year})"
    return raw_name

def get_existing_movie_folder(movie_name: str, target=None) -> Optional[str]:
    """Returns the exact name of an existing movie folder in the selected cloud mount using fuzzy matching."""
    from bot.storage_targets import get_mount_root
    clean_target = clean_folder_name(movie_name)

    cloud_dir = get_mount_root(target) / "Movies"
    
    if cloud_dir.exists():
        for item in cloud_dir.iterdir():
            if item.is_dir():
                clean_item = clean_folder_name(item.name)
                if clean_item == clean_target:
                    return item.name
    return None
