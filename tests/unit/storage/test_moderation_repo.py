"""`ModerationRepo`（#138）：片段加密、到期清空、刪除我的資料只清片段、匯出不含片段。"""

import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import AuditRepo, Change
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


async def test_events_newest_first_without_excerpt(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repo = ModerationRepo(db_sessions, master_key=KEY)
    first = await repo.add(event())
    await repo.add(replace(event(excerpt=None), status="logged"))
    ids = [first] + [await repo.add(event(user_id=n)) for n in range(2, 5)]
    queue, total = await repo.events(statuses=("pending",), limit=2)
    assert [e.id for e in queue] == [ids[3], ids[2]] and total == 4  # 已記錄的不進佇列
    assert not hasattr(queue[0], "excerpt") and not hasattr(queue[0], "content_hash")
    assert (await repo.get(first)) == (await repo.events(statuses=("pending",), limit=10))[0][-1]
    # #207：換頁、不限狀態、指定使用者
    page, total = await repo.events(statuses=("pending",), offset=2, limit=2)
    assert [e.id for e in page] == [ids[1], first] and total == 4
    assert (await repo.events(statuses=None, limit=10))[1] == 5
    mine, total = await repo.events(statuses=None, user_id=3, limit=10)
    assert [e.id for e in mine] == [ids[2]] and total == 1
    assert await repo.get(999) is None
    assert await repo.pending_count() == 4


async def test_same_content_compares_hash_only(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """#207：用 `content_hash` 數同內容的其他事件，已處理、只記錄的也算；不解密。"""
    repo = ModerationRepo(db_sessions, master_key=KEY)
    first = await repo.add(event())
    await repo.add(replace(event(user_id=2, excerpt=None), status="logged"))
    await repo.add(replace(event(), status="false_positive"))
    other = await repo.add(replace(event(), content_hash="cd"))
    assert await repo.same_content(first) == 2  # 不含自己
    assert await repo.same_content(other) == 0
    assert await repo.same_content(999) == 0


def change(event_id: int, action: str = "moderation.resolve") -> Change:
    return Change(7, action, f"moderation_event:{event_id}", None)


async def test_resolve_only_once_and_audited(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    repo = ModerationRepo(db_sessions, master_key=KEY)
    event_id = await repo.add(event())
    args = {"expected": "pending", "change": change(event_id), "now": NOW}
    assert await repo.resolve(event_id, status="false_positive", **args)  # type: ignore[arg-type]
    # 第二個人也從「待處理」處理：沒更新到，不蓋掉、也不多寫稽核
    assert not await repo.resolve(event_id, status="confirmed", **args)  # type: ignore[arg-type]
    (row,) = await rows(db_sessions)
    assert (row.status, row.resolved_by, row.resolved_at) == ("false_positive", 7, NOW)
    (audit,) = await AuditRepo(db_sessions).recent(10)
    assert (audit.action, audit.target, audit.old, audit.new) == (
        "moderation.resolve",
        f"moderation_event:{event_id}",
        {"status": "pending"},
        {"status": "false_positive"},
    )


async def test_view_excerpt_audits_without_content(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repo = ModerationRepo(db_sessions, master_key=KEY)
    event_id = await repo.add(event(excerpt="祕密原文"))
    view = change(event_id, "moderation.view")
    assert await repo.view_excerpt(event_id, change=view, now=NOW) == "祕密原文"
    (audit,) = await AuditRepo(db_sessions).recent(10)
    assert audit.action == "moderation.view" and "祕密原文" not in repr(vars(audit))
    # 片段清空後沒有東西可看，也不寫稽核
    await repo.forget_user(1)
    assert await repo.view_excerpt(event_id, change=view, now=NOW) is None
    assert len(await AuditRepo(db_sessions).recent(10)) == 1
