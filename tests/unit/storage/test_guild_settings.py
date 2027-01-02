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


async def test_mention_hint_defaults_on_and_toggles_with_audit(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repo = GuildSettingsRepo(db_sessions)
    assert (await repo.get(1)).mention_hint is True
    # 已經有資料列（只設過前綴）的伺服器也預設開啟
    await repo.set_prefixes(1, ["$ai"], change=CHANGE, now=NOW)
    assert (await repo.get(1)).mention_hint is True

    hint = Change(5, "guild_mention_hint", "guild:1", None)
    await repo.set_mention_hint(1, False, change=hint, now=NOW)
    await repo.set_mention_hint(2, True, change=hint, now=NOW)
    assert await repo.get(1) == GuildConfig(("$ai",), (), mention_hint=False)
    assert await repo.get(2) == GuildConfig()
    async with db_sessions() as session:
        rows = list(await session.scalars(select(AuditLog).order_by(AuditLog.id)))
    # 伺服器 2 沒有實際變更：不寫
    assert [(r.old, r.new) for r in rows[1:]] == [(True, False)]


async def test_approver_saved_with_role_and_audit(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """核准者和角色一起寫、一筆稽核；改回本人時不留角色（#279）。"""
    repo = GuildSettingsRepo(db_sessions)
    assert ((await repo.get(1)).approver, (await repo.get(1)).approver_role_id) == ("self", None)
    change = Change(5, "guild_approver", "guild:1", None)
    await repo.set_approver(1, "role", 77, change=change, now=NOW)
    assert (await repo.get(1)).approver_role_id == 77
    await repo.set_approver(1, "self", 77, change=change, now=NOW)
    await repo.set_approver(1, "self", None, change=change, now=NOW)  # 沒有變更：不寫
    assert ((await repo.get(1)).approver, (await repo.get(1)).approver_role_id) == ("self", None)
    async with db_sessions() as session:
        rows = list(await session.scalars(select(AuditLog).order_by(AuditLog.id)))
    assert [(r.old, r.new) for r in rows] == [
        ({"approver": "self", "role_id": None}, {"approver": "role", "role_id": 77}),
        ({"approver": "role", "role_id": 77}, {"approver": "self", "role_id": None}),
    ]


async def test_persona_saved_together_and_audit_has_no_content(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repo = GuildSettingsRepo(db_sessions)
    await repo.set_prefixes(1, ["$ai"], change=CHANGE, now=NOW)
    change = Change(5, "guild_persona", "guild:1", None)
    await repo.set_persona(1, ("小盾", "活潑"), change=change, now=NOW)
    assert await repo.get(1) == GuildConfig(("$ai",), persona=("小盾", "活潑"))
    await repo.set_persona(1, None, change=change, now=NOW)
    assert await repo.get(1) == GuildConfig(("$ai",))
    async with db_sessions() as session:
        rows = list(await session.scalars(select(AuditLog).order_by(AuditLog.id)))
    assert [(r.old, r.new) for r in rows[1:]] == [(None, {"chars": 2}), ({"chars": 2}, None)]
