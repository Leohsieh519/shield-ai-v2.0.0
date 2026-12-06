from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from shield_ai.storage.conversations import ConversationRepo
from shield_ai.storage.db import create_engine
from shield_ai.storage.models import Base


@pytest.fixture
async def conversation_repo(tmp_path: Path) -> AsyncIterator[ConversationRepo]:
    """暫存 SQLite 上的對話 repository（資料表結構由 test_migrations 確認和 migration 一致）。"""
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'conv.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield ConversationRepo(async_sessionmaker(engine, expire_on_commit=False))
    await engine.dispose()
