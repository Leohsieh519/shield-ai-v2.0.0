"""`guild_settings` 的讀寫與稽核（#133）。"""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change
from shield_ai.storage.guild_settings import GuildConfig, GuildSettingsRepo
from shield_ai.storage.models import AuditLog

NOW = datetime(2026, 12, 11, tzinfo=UTC)
CHANGE = Change(5, "guild_prefixes", "guild:1", None)


async def test_unset_guild_uses_defaults(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    assert await GuildSettingsRepo(db_sessions).get(1) == GuildConfig()


async def test_set_prefixes_and_channels_with_audit(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repo = GuildSettingsRepo(db_sessions)
    await repo.set_prefixes(1, ["&", "metaai"], change=CHANGE, now=NOW)
    await repo.set_reply_channels(1, [10, 11], change=CHANGE, now=NOW)
    assert await repo.get(1) == GuildConfig(("&", "metaai"), (10, 11))

    async with db_sessions() as session:
        rows = list(await session.scalars(select(AuditLog).order_by(AuditLog.id)))
    assert [(r.actor_id, r.old, r.new) for r in rows] == [
        (5, [], ["&", "metaai"]),
        (5, [], [10, 11]),
    ]


async def test_unchanged_value_writes_nothing(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repo = GuildSettingsRepo(db_sessions)
    # 沒設定過、又設成空的：不建資料列、不寫稽核
    await repo.set_prefixes(1, [], change=CHANGE, now=NOW)
    await repo.set_prefixes(2, ["$ai"], change=CHANGE, now=NOW)
    await repo.set_prefixes(2, ["$ai"], change=CHANGE, now=NOW)
    async with db_sessions() as session:
        assert len(list(await session.scalars(select(AuditLog)))) == 1
