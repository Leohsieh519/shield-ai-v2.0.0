from pathlib import Path

from sqlalchemy import text

from shield_ai.storage.db import create_engine


async def _pragma(url: str, name: str) -> object:
    engine = create_engine(url)
    async with engine.connect() as conn:
        value = (await conn.execute(text(f"PRAGMA {name}"))).scalar_one()
    await engine.dispose()
    return value


async def test_new_db_pragmas(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'new.db'}"
    assert await _pragma(url, "auto_vacuum") == 2  # INCREMENTAL
    assert await _pragma(url, "journal_mode") == "wal"
    assert await _pragma(url, "foreign_keys") == 1


async def test_auto_vacuum_survives_table_creation(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'new.db'}"
    engine = create_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY)"))
    await engine.dispose()
    assert await _pragma(url, "auto_vacuum") == 2
