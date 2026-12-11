"""`ModerationRepo`（#138）：片段加密、到期清空、刪除我的資料只清片段、匯出不含片段。"""

import os
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import ModerationEvent
from shield_ai.storage.moderation import ModerationRepo, NewModerationEvent
from shield_ai.storage.types import unseal

KEY = os.urandom(32)
NOW = datetime(2026, 12, 11, tzinfo=UTC)


def event(
    user_id: int = 1, *, excerpt: str | None = "原文片段", at: datetime = NOW
) -> NewModerationEvent:
    return NewModerationEvent(
        user_id=user_id,
        guild_id=None,
        channel_id=2,
        session_id="s1",
        target="input",
        verdict="block",
        categories=["hate"],
        provider="stub",
        content_hash="ab",
        excerpt=excerpt,
        status="pending",
        created_at=at,
    )


async def rows(sessions: async_sessionmaker[AsyncSession]) -> list[ModerationEvent]:
    async with sessions() as session:
        return list(await session.scalars(select(ModerationEvent).order_by(ModerationEvent.id)))


async def test_excerpt_is_encrypted(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    repo = ModerationRepo(db_sessions, master_key=KEY)
    first = await repo.add(event(excerpt="不能明文存的內容"))
    assert await repo.add(event(excerpt=None)) == first + 1
    stored, empty = await rows(db_sessions)
    assert stored.excerpt is not None and "不能明文存".encode() not in stored.excerpt
    assert unseal(KEY, stored.excerpt) == "不能明文存的內容"
    assert empty.excerpt is None


async def test_clear_excerpts_keeps_events(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    repo = ModerationRepo(db_sessions, master_key=KEY)
    await repo.add(event(at=NOW - timedelta(days=31)))
    await repo.add(event(at=NOW))
    assert await repo.clear_excerpts(before=NOW - timedelta(days=30)) == 1
    old, new = await rows(db_sessions)
    assert old.excerpt is None and old.categories == ["hate"]  # 事件永久保留
    assert new.excerpt is not None
    assert await repo.clear_excerpts(before=NOW - timedelta(days=30)) == 0


async def test_forget_user_only_clears_excerpts(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repo = ModerationRepo(db_sessions, master_key=KEY)
    await repo.add(event(1))
    await repo.add(event(2))
    assert await repo.forget_user(1) == 1
    mine, other = await rows(db_sessions)
    assert (mine.excerpt, mine.status, mine.content_hash) == (None, "pending", "ab")
    assert other.excerpt is not None


async def test_export_user_has_metadata_only(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repo = ModerationRepo(db_sessions, master_key=KEY)
    await repo.add(event(1))
    await repo.add(event(2))
    assert await repo.export_user(1) == [
        {
            "created_at": NOW.isoformat(),
            "target": "input",
            "categories": ["hate"],
            "status": "pending",
        }
    ]
