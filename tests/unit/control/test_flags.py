from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.flags import FlagScope, LayeredFlags
from shield_ai.storage import flags as flags_storage
from shield_ai.storage.audit import AuditRepo, Change
from shield_ai.storage.flags import FlagRepo
from shield_ai.storage.models import AuditLog

NOW = datetime(2026, 12, 11, 4, tzinfo=UTC)
DEV, USER, OTHER = 2, 3, 4
GUILD, OTHER_GUILD, CHANNEL, OTHER_CHANNEL = 100, 200, 300, 400
KEY = "tools.image_gen"

ON, OFF = True, False


def make(db_sessions: async_sessionmaker[AsyncSession], **defaults: bool) -> LayeredFlags:
    return LayeredFlags(FlagRepo(db_sessions), defaults=defaults, clock=lambda: NOW)


@pytest.fixture
def flags(db_sessions: async_sessionmaker[AsyncSession]) -> LayeredFlags:
    return make(db_sessions)


@dataclass
class Case:
    id: str
    expected: bool
    rows: dict[tuple[FlagScope, int], bool]
    default: bool | None = None
    """`config/default.yaml` 的值；None 是沒列出。"""
    guild: int | None = GUILD


CASES = [
    Case("沒有任何設定：預設開啟", ON, {}),
    Case("預設關閉", OFF, {}, default=OFF),
    Case("預設開啟", ON, {}, default=ON),
    # 全域覆蓋預設，兩個方向都可以
    Case("全域關閉預設開啟的", OFF, {("global", 0): OFF}),
    Case("全域開啟預設關閉的", ON, {("global", 0): ON}, default=OFF),
    # 上層關閉 → 下層開不了（02 §2 的範例）
    Case("全域關閉、伺服器開啟", OFF, {("global", 0): OFF, ("guild", GUILD): ON}),
    Case("全域關閉、頻道開啟", OFF, {("global", 0): OFF, ("channel", CHANNEL): ON}),
    Case("全域關閉、使用者開啟", OFF, {("global", 0): OFF, ("user", USER): ON}),
    Case(
        "全域關閉、下面全部開啟",
        OFF,
        {("global", 0): OFF, ("guild", GUILD): ON, ("channel", CHANNEL): ON, ("user", USER): ON},
    ),
    Case("預設關閉、伺服器開啟", OFF, {("guild", GUILD): ON}, default=OFF),
    Case("伺服器關閉、頻道開啟", OFF, {("guild", GUILD): OFF, ("channel", CHANNEL): ON}),
    Case("伺服器關閉、使用者開啟", OFF, {("guild", GUILD): OFF, ("user", USER): ON}),
    Case("頻道關閉、使用者開啟", OFF, {("channel", CHANNEL): OFF, ("user", USER): ON}),
    # 上層開啟 → 下層可以關掉
    Case("全域開啟、伺服器關閉", OFF, {("global", 0): ON, ("guild", GUILD): OFF}),
    Case("全域開啟、頻道關閉", OFF, {("global", 0): ON, ("channel", CHANNEL): OFF}),
    Case("全域開啟、使用者自己關閉", OFF, {("global", 0): ON, ("user", USER): OFF}),
    Case(
        "每一層都開啟",
        ON,
        {("global", 0): ON, ("guild", GUILD): ON, ("channel", CHANNEL): ON, ("user", USER): ON},
    ),
    # 別人、別的地方的設定不影響
    Case("別的伺服器關閉", ON, {("guild", OTHER_GUILD): OFF}),
    Case("別的頻道關閉", ON, {("channel", OTHER_CHANNEL): OFF}),
    Case("別的使用者關閉", ON, {("user", OTHER): OFF}),
    # 私訊沒有伺服器層
    Case("私訊不看伺服器設定", ON, {("guild", GUILD): OFF}, guild=None),
    Case("私訊照樣看全域", OFF, {("global", 0): OFF}, guild=None),
    Case("私訊照樣看使用者", OFF, {("user", USER): OFF}, guild=None),
]


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
async def test_layers(db_sessions: async_sessionmaker[AsyncSession], case: Case) -> None:
    flags = make(db_sessions, **({} if case.default is None else {KEY: case.default}))
    for (scope, scope_id), enabled in case.rows.items():
        await flags.set(scope, scope_id, KEY, enabled, actor_id=DEV, reason=None)

    got = await flags.enabled(KEY, guild_id=case.guild, channel_id=CHANNEL, user_id=USER)

    assert got is case.expected


async def test_other_keys_are_independent(flags: LayeredFlags) -> None:
    await flags.set("global", 0, "tools.web_search", OFF, actor_id=DEV, reason=None)
    assert await flags.enabled(KEY, guild_id=GUILD, channel_id=CHANNEL, user_id=USER)


async def test_change_takes_effect_immediately(flags: LayeredFlags) -> None:
    where: dict[str, Any] = {"guild_id": GUILD, "channel_id": CHANNEL, "user_id": USER}
    await flags.set("guild", GUILD, KEY, OFF, actor_id=DEV, reason=None)
    assert not await flags.enabled(KEY, **where)
    await flags.set("guild", GUILD, KEY, None, actor_id=DEV, reason="恢復")  # 改回沿用上層
    assert await flags.enabled(KEY, **where)


async def test_every_change_is_audited(
    flags: LayeredFlags, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await flags.set("global", 0, KEY, OFF, actor_id=DEV, reason="費用太高")
    await flags.set("global", 0, KEY, OFF, actor_id=DEV, reason="重複")  # 沒有變更，不寫
    await flags.set("global", 0, KEY, ON, actor_id=DEV, reason="恢復")
    await flags.set("user", USER, KEY, OFF, actor_id=USER, reason=None)
    await flags.set("user", USER, KEY, None, actor_id=USER, reason=None)
    await flags.set("user", USER, KEY, None, actor_id=USER, reason=None)  # 本來就沒有，不寫

    rows = await AuditRepo(db_sessions).recent(20)
    got = [(r.actor_id, r.action, r.target, r.old, r.new, r.reason, r.at) for r in reversed(rows)]
    assert got == [
        (DEV, "flag.set", f"global:0:{KEY}", None, False, "費用太高", NOW),
        (DEV, "flag.set", f"global:0:{KEY}", False, True, "恢復", NOW),
        (USER, "flag.set", f"user:{USER}:{KEY}", None, False, None, NOW),
        (USER, "flag.set", f"user:{USER}:{KEY}", False, None, None, NOW),
    ]


async def test_change_rolls_back_when_audit_fails(
    flags: LayeredFlags, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 02 §2：稽核寫不進去時，變更也不能生效
    def broken_audit(session: AsyncSession, change: Change, old: Any, new: Any, at: Any) -> None:
        session.add(AuditLog(actor_id=None, action=change.action, target=change.target, at=at))

    monkeypatch.setattr(flags_storage, "add_audit", broken_audit)
    with pytest.raises(IntegrityError):
        await flags.set("global", 0, KEY, OFF, actor_id=DEV, reason=None)
    assert await flags.enabled(KEY, guild_id=GUILD, channel_id=CHANNEL, user_id=USER)
