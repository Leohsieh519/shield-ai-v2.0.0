"""Alembic 執行環境（async）。

- 連線字串：`alembic.ini` 或呼叫端有設定 `sqlalchemy.url` 就用它（測試用），
  否則讀 `app/settings.py` 的 `DATABASE_URL`。
- 用 `storage/db.py` 的 engine，所以新建的 DB 會在建表前設好 auto_vacuum。
- `render_as_batch=True`：SQLite 不支援大部分 ALTER，Alembic 改用「重建資料表」。
- migration 必須向後相容一個版本（09 文件 §6）：不做破壞性變更。
- FTS5 虛擬表不在 ORM 裡，autogenerate 時略過（`models.include_name`）。
"""

import asyncio
from typing import Any

from alembic import context
from sqlalchemy.engine import Connection

from shield_ai.storage.db import create_engine
from shield_ai.storage.models import Base, include_name

config = context.config
target_metadata = Base.metadata


def _database_url() -> str:
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return url
    from shield_ai.app.settings import load_settings

    return load_settings().database_url


def _configure(**kwargs: Any) -> None:
    context.configure(
        target_metadata=target_metadata,
        render_as_batch=True,
        include_name=include_name,
        **kwargs,
    )


def run_migrations_offline() -> None:
    _configure(url=_database_url(), literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def _run_sync(connection: Connection) -> None:
    _configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_engine(_database_url())
    async with engine.connect() as connection:
        await connection.run_sync(_run_sync)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
