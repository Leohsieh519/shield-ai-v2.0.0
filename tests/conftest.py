from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.catalog import CatalogRepo
from shield_ai.storage.conversations import ConversationRepo
from shield_ai.storage.db import create_engine
from shield_ai.storage.models import Base
from shield_ai.storage.sessions import SessionRepo
from shield_ai.storage.usage import UsageRepo


@pytest.fixture
async def db_sessions(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """暫存 SQLite（資料表結構由 test_migrations 確認和 migration 一致）。"""
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def conversation_repo(db_sessions: async_sessionmaker[AsyncSession]) -> ConversationRepo:
    return ConversationRepo(db_sessions)


@pytest.fixture
def usage_repo(db_sessions: async_sessionmaker[AsyncSession]) -> UsageRepo:
    return UsageRepo(db_sessions)


@pytest.fixture
def session_repo(db_sessions: async_sessionmaker[AsyncSession]) -> SessionRepo:
    return SessionRepo(db_sessions)


@pytest.fixture
def catalog_repo(db_sessions: async_sessionmaker[AsyncSession]) -> CatalogRepo:
    return CatalogRepo(db_sessions)
