"""Teldrive public share link creation for completed uploads."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Optional

import aiohttp

from bot.config import logger
from bot.storage_targets import StorageTarget, get_teldrive_api_key


class _PathNotFound(Exception):
    pass


async def _find_child_folder_id(
    session: aiohttp.ClientSession,
    api_base: str,
    api_key: str,
    parent_path: Optional[str],
    name: str,
) -> Optional[str]:
    params: dict = {"limit": 200}
    if parent_path:
        params["path"] = parent_path

    cursor = None
    while True:
        query = dict(params)
        if cursor:
            query["cursor"] = cursor
        async with session.get(
            f"{api_base}/api/v1/files",
            params=query,
            headers={"X-Api-Key": api_key},
        ) as resp:
            body = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Teldrive list failed: HTTP {resp.status}: {body[:200]}")
            data = json.loads(body)

        for item in data.get("items", []):
            if item.get("name") == name and item.get("kind") == "folder":
                return item.get("id")

        cursor = data.get("nextCursor")
        if not cursor:
            return None


async def _resolve_folder_id(
    session: aiohttp.ClientSession,
    target: StorageTarget,
    api_key: str,
    relative_path: str,
) -> str:
    full_path = target.relative_path_for_link(relative_path).strip("/")
    parts = [part for part in full_path.split("/") if part]
    if not parts:
        raise ValueError("Cannot share the Teldrive root")

    api_base = target.teldrive_api_url.rstrip("/")
    found_id: Optional[str] = None
    for idx, segment in enumerate(parts):
        parent_path = "/".join(parts[:idx]) if idx > 0 else None
        found_id = await _find_child_folder_id(session, api_base, api_key, parent_path, segment)
        if not found_id:
            raise _PathNotFound(f"Teldrive folder not found: {full_path}")
    return found_id


def build_public_url(target: StorageTarget, public_url: str) -> str:
    public_url = str(public_url or "").strip()
    if not public_url:
        return ""
    if public_url.startswith(("http://", "https://")):
        return public_url
    return f"{target.teldrive_public_url.rstrip('/')}/{public_url.lstrip('/')}"


async def create_teldrive_share_link(
    target: StorageTarget,
    relative_folder: str,
) -> Optional[str]:
    """Create a read-only, no-password, no-expiry share for a Teldrive folder.

    Returns the full public URL on success, or ``None`` on any failure.
    Failures are logged and never propagated to the upload flow.
    """
    if target.key != "teldrive" or not target.teldrive_share_links:
        return None
    if not target.teldrive_api_url:
        logger.warning("Teldrive API URL is not configured; skipping share link")
        return None

    api_key = get_teldrive_api_key(target)
    if not api_key:
        logger.warning("Teldrive API key not available; skipping share link for %s", relative_folder)
        return None

    api_base = target.teldrive_api_url.rstrip("/")
    timeout = aiohttp.ClientTimeout(total=30)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            folder_id: Optional[str] = None
            last_error: Optional[Exception] = None
            for attempt in range(3):
                try:
                    folder_id = await _resolve_folder_id(session, target, api_key, relative_folder)
                    break
                except _PathNotFound as exc:
                    last_error = exc
                    if attempt < 2:
                        await asyncio.sleep(1 + attempt)
                except Exception as exc:
                    logger.warning("Teldrive share lookup failed for %s: %s", relative_folder, exc)
                    return None

            if not folder_id:
                logger.warning(
                    "Teldrive share skipped for %s: %s",
                    relative_folder,
                    last_error or "folder not found",
                )
                return None

            headers = {
                "X-Api-Key": api_key,
                "Idempotency-Key": str(uuid.uuid4()),
                "Content-Type": "application/json",
            }
            async with session.post(
                f"{api_base}/api/v1/files/{folder_id}/shares",
                headers=headers,
                json={"permission": "read"},
            ) as resp:
                body = await resp.text()
                if resp.status not in (200, 201):
                    logger.warning(
                        "Teldrive share creation failed for %s: HTTP %s: %s",
                        relative_folder,
                        resp.status,
                        body[:200],
                    )
                    return None
                data = json.loads(body)

            public_url = data.get("publicUrl") or ""
            if not public_url and data.get("token"):
                public_url = f"/share/{data['token']}"
            full_url = build_public_url(target, public_url)
            if not full_url:
                logger.warning("Teldrive share created for %s but no public URL was returned", relative_folder)
                return None
            logger.info("Created Teldrive share link for %s", relative_folder)
            return full_url
    except Exception as exc:
        logger.warning("Teldrive share link failed for %s: %s", relative_folder, exc)
        return None
