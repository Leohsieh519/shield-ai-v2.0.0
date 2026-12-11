import io
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.memory.profile import ProfileStore
from shield_ai.memory.store import MemoryStore
from shield_ai.storage.catalog import CatalogRepo
from shield_ai.storage.conversations import ConversationRepo
from shield_ai.storage.db import create_engine
from shield_ai.storage.migrate import upgrade_to_head
from shield_ai.storage.models import Base
from shield_ai.storage.quotas import QuotaRepo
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
def quota_repo(db_sessions: async_sessionmaker[AsyncSession]) -> QuotaRepo:
    return QuotaRepo(db_sessions)


@pytest.fixture
def session_repo(db_sessions: async_sessionmaker[AsyncSession]) -> SessionRepo:
    return SessionRepo(db_sessions)


@pytest.fixture
def catalog_repo(db_sessions: async_sessionmaker[AsyncSession]) -> CatalogRepo:
    return CatalogRepo(db_sessions)


@pytest.fixture
def migrated_db(tmp_path: Path) -> str:
    """跑過 migration 的暫存 SQLite：FTS5 的虛擬表與 trigger 只在 migration 裡。"""
    url = f"sqlite+aiosqlite:///{tmp_path / 'migrated.db'}"
    upgrade_to_head(url)
    return url


@pytest.fixture
async def migrated_sessions(migrated_db: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(migrated_db)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def memory_store(migrated_sessions: async_sessionmaker[AsyncSession]) -> MemoryStore:
    return MemoryStore(migrated_sessions)


def _pdf(*pages: str, password: str = "", owner: str = "") -> bytes:
    """每頁一行英文字（Helvetica）的小 PDF；空字串 = 沒有文字的頁面（像掃描檔）。"""
    writer = PdfWriter()
    font = writer._add_object(
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
    )
    for text in pages:
        page = writer.add_blank_page(200, 200)
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode() if text else b"")
        page[NameObject("/Contents")] = writer._add_object(stream)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
    if password or owner:
        writer.encrypt(password, owner or None, algorithm="AES-128")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.fixture
def make_pdf() -> Callable[..., bytes]:
    """在測試裡產生 PDF，不放二進位 fixture 檔。"""
    return _pdf


@pytest.fixture
def profile_store(db_sessions: async_sessionmaker[AsyncSession]) -> ProfileStore:
    return ProfileStore(db_sessions)
