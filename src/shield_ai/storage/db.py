"""SQLAlchemy async engine（docs/09-deployment.md §4）。

SQLite 每條連線都要設定的 PRAGMA 在這裡統一處理，Alembic 也用同一個 engine，
所以「新建 DB 時先設 auto_vacuum、再建表」這個順序不會被打亂。
"""

from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

WAL_LIMIT_BYTES = 8 * 1024 * 1024
"""checkpoint 之後 WAL 檔最多留這麼大；不設的話會停在寫入高峰時的大小。"""


def _set_sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    # auto_vacuum 只有在建任何表之前設定才有效（建好後再改要整庫 VACUUM）。
    # 對已經有資料表的 DB 執行是 no-op，所以每次連線都設，新建的 DB 自然會套用。
    # 必須在切 WAL 之前：切 WAL 會寫入 DB 檔頭，之後就改不了。
    cursor.execute("PRAGMA auto_vacuum=INCREMENTAL")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute(f"PRAGMA journal_size_limit={WAL_LIMIT_BYTES}")
    cursor.close()


def create_engine(url: str) -> AsyncEngine:
    """建立 async engine；SQLite 會在每條連線設定 WAL、外鍵與 auto_vacuum。"""
    engine = create_async_engine(url)
    if engine.dialect.name == "sqlite":
        event.listen(engine.sync_engine, "connect", _set_sqlite_pragmas)
    return engine


async def reclaim_space(url: str) -> None:
    """把刪除資料後空出來的頁還給檔案系統（每天清理之後執行，09 §4）。"""
    engine = create_engine(url)
    try:
        async with engine.connect() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            assert raw is not None  # 剛連上的連線
            # incremental_vacuum 每取一列才回收一頁：一般的 execute 只會回收 1 頁，
            # executescript 才會執行到完
            await raw.executescript("PRAGMA incremental_vacuum")
            # 在 WAL 模式下，checkpoint 之後 DB 檔才會真的變小
            await conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
    finally:
        await engine.dispose()
