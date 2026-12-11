from datetime import UTC, datetime
from pathlib import Path

from shield_ai.app.backup import seconds_until_next, sqlite_path


def test_seconds_until_next_same_day() -> None:
    now = datetime(2026, 12, 5, 19, 30, tzinfo=UTC)
    assert seconds_until_next(now, 20) == 30 * 60


def test_seconds_until_next_wraps_to_tomorrow() -> None:
    now = datetime(2026, 12, 5, 20, 0, tzinfo=UTC)
    assert seconds_until_next(now, 20) == 24 * 3600


def test_sqlite_path() -> None:
    assert sqlite_path("sqlite+aiosqlite:///data/shield.db") == Path("data/shield.db")


def test_seconds_until_next_with_minute() -> None:
    now = datetime(2026, 12, 5, 20, 10, tzinfo=UTC)  # 備份之後、清理之前
    assert seconds_until_next(now, 20, 30) == 20 * 60
