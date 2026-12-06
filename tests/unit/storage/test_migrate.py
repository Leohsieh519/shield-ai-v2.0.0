import sqlite3
from pathlib import Path

from shield_ai.storage.migrate import upgrade_to_head


def _tables(db: Path) -> set[str]:
    with sqlite3.connect(db) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_creates_folder_and_tables(tmp_path: Path) -> None:
    db = tmp_path / "new" / "shield.db"
    upgrade_to_head(f"sqlite+aiosqlite:///{db}")
    assert {"conversations", "conversation_messages", "alembic_version"} <= _tables(db)
    upgrade_to_head(f"sqlite+aiosqlite:///{db}")  # 已經是最新版時什麼都不做
