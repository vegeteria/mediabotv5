import json
import os
import threading
from pathlib import Path
from typing import Optional

# Stored under the persisted ./data volume inside the container.
_DEFAULT_SETTINGS_FILE = Path(__file__).parent.parent / "data" / "user_settings.json"
SETTINGS_FILE = Path(os.getenv("USER_SETTINGS_FILE", str(_DEFAULT_SETTINGS_FILE))).expanduser()
LEGACY_SETTINGS_FILE = Path(__file__).parent.parent / "user_settings.json"


class UserSettingsManager:
    def __init__(self, filepath: Path):
        self.filepath = filepath
        self.settings = {}
        self._lock = threading.RLock()
        self._load()

    def _load(self):
        with self._lock:
            source = self.filepath
            if not source.exists() and LEGACY_SETTINGS_FILE.exists():
                source = LEGACY_SETTINGS_FILE
            if source.exists():
                try:
                    with open(source, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    self.settings = data if isinstance(data, dict) else {}
                except (json.JSONDecodeError, OSError):
                    self.settings = {}
            else:
                self.settings = {}

            # Migrate legacy project-root settings into the persisted data dir.
            if source == LEGACY_SETTINGS_FILE and source != self.filepath:
                self._save()

    def _save(self):
        with self._lock:
            try:
                self.filepath.parent.mkdir(parents=True, exist_ok=True)
                tmp_path = self.filepath.with_name(f"{self.filepath.name}.tmp.{os.getpid()}")
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(self.settings, f, indent=4)
                os.replace(tmp_path, self.filepath)
            except OSError:
                try:
                    if "tmp_path" in locals() and tmp_path.exists():
                        tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _user_dict(self, user_id: int) -> dict:
        user_str = str(user_id)
        value = self.settings.get(user_str)
        if not isinstance(value, dict):
            value = {}
            self.settings[user_str] = value
        return value

    def set_user_throttle(self, user_id: int, tasks: int):
        with self._lock:
            self._user_dict(user_id)["throttle"] = tasks
            self._save()

    def get_user_throttle(self, user_id: int) -> int:
        with self._lock:
            user = self.settings.get(str(user_id))
            if isinstance(user, dict) and "throttle" in user:
                return user["throttle"]

        try:
            return int(os.environ.get("THROTTLE_TASKS", 10))
        except ValueError:
            return 10

    def set_user_target(self, user_id: int, target_key: str):
        with self._lock:
            self._user_dict(user_id)["upload_target"] = target_key
            self._save()

    def get_user_target(self, user_id: int) -> Optional[str]:
        with self._lock:
            user = self.settings.get(str(user_id))
            if isinstance(user, dict):
                value = user.get("upload_target")
                if isinstance(value, str) and value.strip():
                    return value.strip()
            return None


user_settings = UserSettingsManager(SETTINGS_FILE)
