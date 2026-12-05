"""SQLAlchemy async engine（docs/09-deployment.md §4）。

SQLite 每條連線都要設定的 PRAGMA 在這裡統一處理，Alembic 也用同一個 engine，
所以「新建 DB 時先設 auto_vacuum、再建表」這個順序不會被打亂。
"""

from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def _set_sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    # auto_vacuum 只有在建任何表之前設定才有效（建好後再改要整庫 VACUUM）。
    # 對已經有資料表的 DB 執行是 no-op，所以每次連線都設，新建的 DB 自然會套用。
    # 必須在切 WAL 之前：切 WAL 會寫入 DB 檔頭，之後就改不了。
    cursor.execute("PRAGMA auto_vacuum=INCREMENTAL")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def create_engine(url: str) -> AsyncEngine:
    """建立 async engine；SQLite 會在每條連線設定 WAL、外鍵與 auto_vacuum。"""
    engine = create_async_engine(url)
    if engine.dialect.name == "sqlite":
        event.listen(engine.sync_engine, "connect", _set_sqlite_pragmas)
    return engine
