"""Storage target definitions and per-user destination resolution.

Two upload targets are supported:
  - gdrive  : existing Google Drive remote + mount
  - teldrive: self-hosted Teldrive remote + mount + public share API

A user's saved choice lives in ``user_settings.json``. When a user has not
chosen a target, ``DEFAULT_UPLOAD_TARGET`` (Teldrive by default) is used.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from bot.config import logger


@dataclass(frozen=True)
class StorageTarget:
    key: str
    label: str
    remote_name: str
    remote_base: str
    mount_dir: Path
    rc_url: str
    rclone_binary: str
    upload_flags: tuple[str, ...]
    index_url: str = ""
    cloud_link_base: str = ""
    teldrive_api_url: str = ""
    teldrive_public_url: str = ""
    teldrive_api_key_file: Optional[Path] = None
    teldrive_share_links: bool = False

    def build_remote_path(self, remote_folder: str = "") -> str:
        """Build ``remote:base/folder`` with normalized slashes."""
        parts: list[str] = []
        base = (self.remote_base or "").strip("/")
        folder = str(remote_folder or "").strip("/")
        if base:
            parts.append(base)
        if folder:
            parts.append(folder)
        suffix = "/".join(parts)
        return f"{self.remote_name}:{suffix}" if suffix else f"{self.remote_name}:"

    def mount_root(self) -> Path:
        """Filesystem mount path including an optional remote base dir."""
        path = Path(self.mount_dir)
        base = (self.remote_base or "").strip("/")
        if base:
            path = path / base
        return path

    def relative_path_for_link(self, path: str = "") -> str:
        """Path relative to the Teldrive drive root (including base dir)."""
        parts: list[str] = []
        base = (self.remote_base or "").strip("/")
        sub = str(path or "").strip("/")
        if base:
            parts.append(base)
        if sub:
            parts.append(sub)
        return "/".join(parts)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _default_gdrive_binary() -> str:
    # Keep GDrive on the stock system binary so existing behaviour is untouched.
    candidate = Path("/usr/bin/rclone")
    return str(candidate) if candidate.exists() else "rclone"


GDRIVE_UPLOAD_FLAGS = (
    "--drive-chunk-size", "16M",      # Rapid-fire chunks are REQUIRED to bypass Oracle TCP shaping
    "--transfers", "4",
    "--checkers", "8",
    "--multi-thread-streams", "4",
    "--use-mmap",
    "--bind", "0.0.0.0",              # Bypass buggy Oracle IPv6 peering
    "--disable-http2",                # Prevents HTTP/2 multiplexing from getting caught by single-connection QoS
    "--fast-list",
    "-P",
    "--stats", "2s",
)

TELDRIVE_UPLOAD_FLAGS = (
    "--transfers", "1",               # Conservative Telegram/Teldrive concurrency
    "--checkers", "2",
    "-P",
    "--stats", "2s",
)

TARGETS: dict[str, StorageTarget] = {
    "gdrive": StorageTarget(
        key="gdrive",
        label="Google Drive",
        remote_name=os.getenv("GDRIVE_REMOTE", os.getenv("RCLONE_REMOTE", "gdrive")),
        remote_base=os.getenv("GDRIVE_BASE_DIR", os.getenv("RCLONE_BASE_DIR", "")).strip(),
        mount_dir=Path(os.getenv("GDRIVE_MOUNT_DIR", os.getenv("RCLONE_MOUNT_DIR", "/mnt/gdrive"))),
        rc_url=os.getenv("GDRIVE_RC_URL", os.getenv("RCLONE_RC_URL", "http://localhost:5572")).rstrip("/"),
        rclone_binary=os.getenv("GDRIVE_RCLONE_BINARY", _default_gdrive_binary()),
        upload_flags=GDRIVE_UPLOAD_FLAGS,
        index_url=os.getenv("GDRIVE_INDEX_URL", os.getenv("INDEX_URL", "")),
        cloud_link_base=os.getenv("GDRIVE_CLOUD_LINK_BASE", os.getenv("CLOUD_LINK_BASE", "")),
    ),
    "teldrive": StorageTarget(
        key="teldrive",
        label="Teldrive",
        remote_name=os.getenv("TELDRIVE_REMOTE", "teldrive"),
        remote_base=os.getenv("TELDRIVE_BASE_DIR", "").strip(),
        mount_dir=Path(os.getenv("TELDRIVE_MOUNT_DIR", "/mnt/teldrive")),
        rc_url=os.getenv("TELDRIVE_RC_URL", "http://127.0.0.1:5573").rstrip("/"),
        rclone_binary=os.getenv("TELDRIVE_RCLONE_BINARY", "/usr/local/bin/rclone"),
        upload_flags=TELDRIVE_UPLOAD_FLAGS,
        index_url="",
        cloud_link_base="",
        teldrive_api_url=os.getenv("TELDRIVE_API_URL", "http://127.0.0.1:3257").rstrip("/"),
        teldrive_public_url=os.getenv("TELDRIVE_PUBLIC_URL", "https://teldrive.mhspace.store").rstrip("/"),
        teldrive_api_key_file=Path(
            os.path.expanduser(os.getenv("TELDRIVE_API_KEY_FILE", "~/.config/teldrive/api_key"))
        ),
        teldrive_share_links=_env_bool("TELDRIVE_SHARE_LINKS", True),
    ),
}

_ALIASES = {
    "g": "gdrive",
    "gdrive": "gdrive",
    "google": "gdrive",
    "google drive": "gdrive",
    "google_drive": "gdrive",
    "googledrive": "gdrive",
    "gd": "gdrive",
    "t": "teldrive",
    "teldrive": "teldrive",
    "tel": "teldrive",
    "td": "teldrive",
    "telegram": "teldrive",
}


def resolve_target_alias(value: Optional[str]) -> Optional[str]:
    """Map user input such as ``T``/``teldrive`` to a canonical target key."""
    if not value:
        return None
    normalized = re.sub(r"\s+", " ", str(value).strip().lower())
    return _ALIASES.get(normalized)


def get_target(key_or_alias: Optional[str]) -> Optional[StorageTarget]:
    if not key_or_alias:
        return None
    key = key_or_alias if key_or_alias in TARGETS else resolve_target_alias(key_or_alias)
    return TARGETS.get(key) if key else None


def get_all_targets() -> tuple[StorageTarget, ...]:
    return tuple(TARGETS.values())


def get_default_target() -> StorageTarget:
    configured = os.getenv("DEFAULT_UPLOAD_TARGET", "teldrive").strip()
    if not configured:
        return TARGETS["teldrive"]
    key = resolve_target_alias(configured)
    if key and key in TARGETS:
        return TARGETS[key]
    logger.warning("Invalid DEFAULT_UPLOAD_TARGET=%r; falling back to teldrive", configured)
    return TARGETS["teldrive"]


def get_user_target(user_id=None) -> StorageTarget:
    """Resolve a user's upload target, falling back to the default target."""
    if user_id is not None:
        try:
            from bot.user_settings import user_settings
            saved = user_settings.get_user_target(user_id)
        except Exception:
            saved = None
        if saved:
            target = get_target(saved)
            if target:
                return target
            logger.warning("User %s has unknown upload target %r; using default", user_id, saved)
    return get_default_target()


def get_mount_root(target: Optional[StorageTarget] = None) -> Path:
    return (target or get_default_target()).mount_root()


def get_teldrive_api_key(target: Optional[StorageTarget] = None) -> Optional[str]:
    """Load the Teldrive API key from env, key file, or rclone config."""
    env_key = os.getenv("TELDRIVE_API_KEY", "").strip()
    if env_key:
        return env_key

    t = target or TARGETS["teldrive"]
    if t.teldrive_api_key_file:
        try:
            key = Path(t.teldrive_api_key_file).expanduser().read_text(encoding="utf-8").strip()
            if key:
                return key
        except OSError:
            pass

    # Fallback: read [teldrive] api_key from the mounted rclone config.
    cfg_candidates = []
    if os.getenv("RCLONE_CONFIG"):
        cfg_candidates.append(Path(os.getenv("RCLONE_CONFIG", "")).expanduser())
    cfg_candidates.append(Path.home() / ".config" / "rclone" / "rclone.conf")
    for cfg_path in cfg_candidates:
        try:
            if not cfg_path.exists():
                continue
            section = None
            for line in cfg_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                stripped = line.strip()
                if stripped.startswith("[") and stripped.endswith("]"):
                    section = stripped[1:-1].strip()
                    continue
                if section == "teldrive" and "=" in stripped:
                    k, v = stripped.split("=", 1)
                    if k.strip() == "api_key":
                        key = v.strip().strip('"').strip("'")
                        if key:
                            return key
        except OSError:
            continue
    return None
