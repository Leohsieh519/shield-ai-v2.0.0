from pathlib import Path

from sqlalchemy import text

from shield_ai.storage.db import WAL_LIMIT_BYTES, create_engine, reclaim_space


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
    assert await _pragma(url, "journal_size_limit") == WAL_LIMIT_BYTES


async def test_auto_vacuum_survives_table_creation(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{tmp_path / 'new.db'}"
    engine = create_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY)"))
    await engine.dispose()
    assert await _pragma(url, "auto_vacuum") == 2


async def test_reclaim_space_shrinks_file_while_bot_is_connected(tmp_path: Path) -> None:
    db = tmp_path / "new.db"
    url = f"sqlite+aiosqlite:///{db}"
    engine = create_engine(url)  # bot 自己的連線一直開著
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, body BLOB)"))
        for _ in range(100):
            await conn.execute(text("INSERT INTO t (body) VALUES (randomblob(20000))"))
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM t WHERE id > 1"))
    await reclaim_space(url)
    assert db.stat().st_size < 100_000  # 原本約 2 MB
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM t"))).scalar_one() == 1
        assert (await conn.execute(text("PRAGMA integrity_check"))).scalar_one() == "ok"
    await engine.dispose()
