"""Per-user request tracking persisted to JSON."""

import json
import threading
from datetime import date, timezone
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).parent.parent / "data"

_DATE_FMT = "%Y-%m-%d"


class StatsTracker:
    """Thread-safe daily counter backed by JSON.

    Tracks both general requests and per-user search counts::

        {
          "requests": {
            "2026-07-03": {
              "total": 42,
              "users": { "123456789": 5, "987654321": 37 }
            }
          },
          "searches": {
            "2026-07-03": {
              "total": 3,
              "users": { "123456789": 3 }
            }
          }
        }
    """

    def __init__(self, path: str | Path = "data/stats.json") -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {}
        self._load()

    # ── persistence ──

    def _load(self) -> None:
        if self._path.exists() and self._path.stat().st_size > 0:
            with self._lock:
                with open(self._path, "r", encoding="utf-8") as f:
                    self._data = json.load(f)
        else:
            self._data = {"requests": {}, "searches": {}}
            self._save()

    def _save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._data, f, indent=2, ensure_ascii=False)
        tmp.replace(self._path)

    # ── today helpers ──

    @staticmethod
    def _today_key() -> str:
        return date.today().isoformat()

    def _ensure_today(self) -> dict:
        key = self._today_key()
        day = self._data["requests"].get(key)
        if day is None:
            day = {"total": 0, "users": {}}
            self._data["requests"][key] = day
        return day

    # ── public api — requests ──

    def increment(self, user_id: str) -> None:
        with self._lock:
            day = self._ensure_today()
            day["total"] += 1
            day["users"][user_id] = day["users"].get(user_id, 0) + 1
            self._save()

    def get_user_today(self, user_id: str) -> int:
        with self._lock:
            day = self._data["requests"].get(self._today_key())
            if day is None:
                return 0
            return day["users"].get(user_id, 0)

    # ── public api — searches ──

    def _ensure_today_searches(self) -> dict:
        key = self._today_key()
        if "searches" not in self._data:
            self._data["searches"] = {}
        day = self._data["searches"].get(key)
        if day is None:
            day = {"total": 0, "users": {}}
            self._data["searches"][key] = day
        return day

    def increment_search(self, user_id: str) -> None:
        with self._lock:
            day = self._ensure_today_searches()
            day["total"] += 1
            day["users"][user_id] = day["users"].get(user_id, 0) + 1
            self._save()

    def get_user_search_today(self, user_id: str) -> int:
        with self._lock:
            sd = self._data.get("searches", {})
            day = sd.get(self._today_key())
            if day is None:
                return 0
            return day["users"].get(user_id, 0)

    def get_total_today(self) -> int:
        with self._lock:
            day = self._data["requests"].get(self._today_key())
            return day["total"] if day else 0

    def get_unique_users_today(self) -> int:
        with self._lock:
            day = self._data["requests"].get(self._today_key())
            return len(day["users"]) if day else 0

    def get_total_requests(self) -> int:
        with self._lock:
            return sum(d["total"] for d in self._data["requests"].values())
