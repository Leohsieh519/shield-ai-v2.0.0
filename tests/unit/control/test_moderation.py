"""`ViolationRecorder`（#138）：block 進佇列並存片段、warn 只記錄、HMAC 雜湊、每日清理。"""

import hashlib
import os
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.moderation import ViolationRecorder, hash_key
from shield_ai.safety.moderation.categories import Action, Category
from shield_ai.safety.moderation.moderator import Verdict
from shield_ai.safety.moderation.violations import ModerationEvent, Target
from shield_ai.storage.models import ModerationEvent as Row
from shield_ai.storage.moderation import ModerationRepo
from shield_ai.storage.types import unseal

KEY = os.urandom(32)
NOW = datetime(2026, 12, 11, tzinfo=UTC)


def event(
    action: Action, content: str, *, target: Target = "input", prompt: str | None = None
) -> ModerationEvent:
    verdict = Verdict(action, frozenset({Category.THREAT, Category.HATE}), "stub")
    return ModerationEvent(1, 3, 2, "s1", target, verdict, content, prompt)


def recorder(sessions: async_sessionmaker[AsyncSession], now: datetime = NOW) -> ViolationRecorder:
    repo = ModerationRepo(sessions, master_key=KEY)
    return ViolationRecorder(repo, hash_key=hash_key(KEY), clock=lambda: now)


async def rows(sessions: async_sessionmaker[AsyncSession]) -> list[Row]:
    async with sessions() as session:
        return list(await session.scalars(select(Row).order_by(Row.id)))


async def test_block_is_pending_with_excerpt(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    assert await recorder(db_sessions).record(event(Action.BLOCK, "壞" * 1500)) is None
    (row,) = await rows(db_sessions)
    assert (row.user_id, row.guild_id, row.channel_id, row.session_id) == (1, 3, 2, "s1")
    assert (row.target, row.verdict, row.status) == ("input", "block", "pending")
    assert row.categories == ["hate", "threat"] and row.provider == "stub"
    assert row.excerpt is not None and unseal(KEY, row.excerpt) == "壞" * 1000
    assert row.created_at == NOW


async def test_warn_is_logged_without_excerpt(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await recorder(db_sessions).record(event(Action.WARN, "粗話"))
    (row,) = await rows(db_sessions)
    assert (row.verdict, row.status, row.excerpt) == ("warn", "logged", None)


async def test_response_excerpt_includes_prompt_tail(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    blocked = event(Action.BLOCK, "回答", target="response", prompt="前" * 500 + "誘導")
    await recorder(db_sessions).record(blocked)
    (row,) = await rows(db_sessions)
    assert row.excerpt is not None
    assert unseal(KEY, row.excerpt) == f"【提問】\n{'前' * 298}誘導\n\n【回答】\n回答"


async def test_hash_is_keyed(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    """同內容同雜湊（找反覆被擋的內容）；不是純 SHA-256，也不是直接用 MASTER_KEY。"""
    rec = recorder(db_sessions)
    await rec.record(event(Action.WARN, "短句"))
    await rec.record(event(Action.BLOCK, "短句"))
    first, second = await rows(db_sessions)
    assert first.content_hash == second.content_hash
    assert first.content_hash != hashlib.sha256("短句".encode()).hexdigest()
    assert hash_key(KEY) != KEY and len(hash_key(KEY)) == 32


async def test_clean_up_clears_excerpts_after_30_days(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await recorder(db_sessions, NOW - timedelta(days=31)).record(event(Action.BLOCK, "舊"))
    await recorder(db_sessions, NOW - timedelta(days=29)).record(event(Action.BLOCK, "新"))
    assert await recorder(db_sessions).clean_up() == 1
    old, new = await rows(db_sessions)
    assert old.excerpt is None and new.excerpt is not None
