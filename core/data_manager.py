"""Centralized JSON data manager for all persistent configuration."""

import json
import os
import threading
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).parent.parent / "data"

_FEATURES_DEFAULT = {
    "chat_enabled": True,
    "search_enabled": True,
    "image_enabled": True,
    "edit_image_enabled": False,
    "code_enabled": True,
    "moderation_enabled": True,
    "memory_enabled": True,
    "access_control_enabled": True,
    "calculate_enabled": True,
    "discord_info_enabled": True,
    "weather_alerts_enabled": True,
    "forecast_enabled": True,
    "observation_enabled": True,
    "work_suspension_enabled": True,
    "crawler_enabled": True,
    "vision_enabled": True,
}

_WHITELIST_DEFAULT = {"users": [], "channels": [], "guilds": []}
_BLACKLIST_DEFAULT = {"users": [], "channels": []}
_USER_PREFS_DEFAULT = {"memory": True, "image": True, "search": False, "code": True}

_LIMITS_DEFAULT = {
    "global_daily_limit": 10,
    "specific_limits": {},
}


class DataManager:
    """Thread-safe JSON file CRUD. All bot configuration lives here."""

    _lock = threading.Lock()

    @classmethod
    def init(cls) -> None:
        """Ensure data directory and all required JSON files exist."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        cls._ensure("features.json", _FEATURES_DEFAULT)
        cls._ensure("whitelist.json", _WHITELIST_DEFAULT)
        cls._ensure("blacklist.json", _BLACKLIST_DEFAULT)
        cls._ensure("user_prefs.json", {})
        cls._ensure("limits.json", _LIMITS_DEFAULT)

    @classmethod
    def _ensure(cls, name: str, default: dict) -> None:
        path = DATA_DIR / name
        if not path.exists():
            cls._save(path, default)

    @classmethod
    def _load(cls, path: Path) -> Any:
        with cls._lock:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)

    @classmethod
    def _save(cls, path: Path, data: Any) -> None:
        with cls._lock:
            tmp = path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            tmp.replace(path)

    # ── Features ──

    @classmethod
    def get_features(cls) -> dict[str, bool]:
        return cls._load(DATA_DIR / "features.json")

    @classmethod
    def set_feature(cls, key: str, value: bool) -> None:
        path = DATA_DIR / "features.json"
        data = cls._load(path)
        data[key] = value
        cls._save(path, data)

    # ── Whitelist ──

    @classmethod
    def get_whitelist(cls) -> dict[str, list[str]]:
        return cls._load(DATA_DIR / "whitelist.json")

    @classmethod
    def add_whitelist(cls, id_: str, type_: str) -> None:
        path = DATA_DIR / "whitelist.json"
        data = cls._load(path)
        data.setdefault(type_, [])
        if id_ not in data[type_]:
            data[type_].append(id_)
        cls._save(path, data)

    @classmethod
    def remove_whitelist(cls, id_: str, type_: str) -> None:
        path = DATA_DIR / "whitelist.json"
        data = cls._load(path)
        data.setdefault(type_, [])
        data[type_] = [i for i in data[type_] if i != id_]
        cls._save(path, data)

    # ── Blacklist ──

    @classmethod
    def get_blacklist(cls) -> dict[str, list[str]]:
        return cls._load(DATA_DIR / "blacklist.json")

    @classmethod
    def add_blacklist(cls, id_: str, type_: str) -> None:
        path = DATA_DIR / "blacklist.json"
        data = cls._load(path)
        data.setdefault(type_, [])
        if id_ not in data[type_]:
            data[type_].append(id_)
        cls._save(path, data)

    @classmethod
    def remove_blacklist(cls, id_: str, type_: str) -> None:
        path = DATA_DIR / "blacklist.json"
        data = cls._load(path)
        data.setdefault(type_, [])
        data[type_] = [i for i in data[type_] if i != id_]
        cls._save(path, data)

    # ── Access Control ──

    @classmethod
    def check_access(cls, user_id: str, guild_id: str | None = None) -> bool:
        """Check if a user (and optional guild) is allowed to use the bot.

        Rules:
        1. Blacklist always wins — blacklisted users are always rejected,
           regardless of ``access_control_enabled``.
        2. Server whitelisted → everyone in that server is allowed.
        3. User whitelisted → allowed anywhere (even in non-whitelisted servers).
        4. If the relevant whitelist is empty, access is granted.
        """
        # Step 1 — Blacklist always applies
        blacklist = cls.get_blacklist()
        if str(user_id) in blacklist.get("users", []):
            return False

        # Step 2 — Whitelist checks are gated by feature toggle
        if not cls.get_features().get("access_control_enabled", True):
            return True

        whitelist = cls.get_whitelist()
        if guild_id:
            guild_ids = whitelist.get("guilds", [])
            if guild_ids:
                if str(guild_id) in guild_ids:
                    return True          # server whitelisted → everyone allowed
                # server NOT whitelisted → fallback to user whitelist
                user_ids = whitelist.get("users", [])
                if user_ids and str(user_id) not in user_ids:
                    return False
            else:
                # no guild whitelist → rely on user whitelist
                user_ids = whitelist.get("users", [])
                if user_ids and str(user_id) not in user_ids:
                    return False
        else:
            # DM context → check user whitelist
            user_ids = whitelist.get("users", [])
            if user_ids and str(user_id) not in user_ids:
                return False

        return True

    # ── User Preferences ──

    @classmethod
    def get_user_prefs(cls, user_id: str) -> dict[str, bool]:
        path = DATA_DIR / "user_prefs.json"
        data = cls._load(path)
        defaults = dict(_USER_PREFS_DEFAULT)
        saved = data.get(user_id, {})
        defaults.update(saved)
        return defaults

    @classmethod
    def set_user_pref(cls, user_id: str, key: str, value: bool) -> None:
        path = DATA_DIR / "user_prefs.json"
        data = cls._load(path)
        if user_id not in data:
            data[user_id] = dict(_USER_PREFS_DEFAULT)
        data[user_id][key] = value
        cls._save(path, data)

    # ── Limits ──

    @classmethod
    def get_limits(cls) -> dict:
        return cls._load(DATA_DIR / "limits.json")

    @classmethod
    def set_global_daily_limit(cls, limit: int) -> None:
        path = DATA_DIR / "limits.json"
        data = cls._load(path)
        data["global_daily_limit"] = limit
        cls._save(path, data)

    @classmethod
    def get_specific_limits(cls) -> dict[str, int]:
        return cls._load(DATA_DIR / "limits.json").get("specific_limits", {})

    @classmethod
    def set_specific_limit(cls, user_id: str, limit: int) -> None:
        path = DATA_DIR / "limits.json"
        data = cls._load(path)
        data.setdefault("specific_limits", {})[user_id] = limit
        cls._save(path, data)

    @classmethod
    def remove_specific_limit(cls, user_id: str) -> None:
        path = DATA_DIR / "limits.json"
        data = cls._load(path)
        data.setdefault("specific_limits", {}).pop(user_id, None)
        cls._save(path, data)
