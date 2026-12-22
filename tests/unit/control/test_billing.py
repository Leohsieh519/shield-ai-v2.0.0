"""計費模式與等級（05 §4、P3-7 PR A、#318）。"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.billing import BILLING_MODE, Billing, BillingMode, BillingStatus, Scheduled
from shield_ai.memory.profile import ProfileStore
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import AuditRepo
from shield_ai.storage.models import Model, Provider, RuntimeSetting
from shield_ai.storage.tiers import TierInfo, TierRepo
from shield_ai.storage.usage import UsageRepo

NOW = datetime(2026, 12, 22, 4, tzinfo=UTC)
DEV = 1
USER, GUILD, ROLE = 10, 20, 30
FREE = TierInfo("free", "免費", 0, 20, True)
PLUS = TierInfo("plus", "進階", 10, 100, False)
PRO = TierInfo("pro", "專業", 20, 0, False)

Sessions = async_sessionmaker[AsyncSession]


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def billing(db_sessions: Sessions, clock: Clock) -> Billing:
    return Billing(
        AccessRepo(db_sessions), TierRepo(db_sessions), UsageRepo(db_sessions), clock=clock
    )


@pytest.fixture
async def tiers(billing: Billing) -> None:
    for tier in (FREE, PLUS, PRO):
        await billing.save_tier(tier, actor_id=DEV)


async def _actions(db: Sessions) -> list[str]:
    return [r.action for r in reversed(await AuditRepo(db).recent(50))]


# ── 計費模式 ──


async def test_default_is_trial(billing: Billing) -> None:
    assert await billing.status() == BillingStatus(BillingMode.TRIAL)


@pytest.mark.usefixtures("tiers")
async def test_switch_is_audited_once(billing: Billing, db_sessions: Sessions) -> None:
    await billing.switch(BillingMode.PAID, actor_id=DEV, reason="上線")
    assert await billing.status() == BillingStatus(BillingMode.PAID)
    await billing.switch(BillingMode.PAID, actor_id=DEV, reason="再按一次")
    [row, *_] = await AuditRepo(db_sessions).recent(1)
    assert (row.actor_id, row.action, row.target) == (DEV, "billing.set", f"runtime:{BILLING_MODE}")
    assert (row.old, row.new, row.reason) == (None, {"mode": "paid", "next": None}, "上線")
    assert (await _actions(db_sessions)).count("billing.set") == 1


@pytest.mark.usefixtures("tiers")
async def test_schedule_takes_effect_on_read(billing: Billing, clock: Clock) -> None:
    at = NOW + timedelta(days=1)
    await billing.schedule(BillingMode.PAID, at, actor_id=DEV, reason=None)
    assert await billing.status() == BillingStatus(
        BillingMode.TRIAL, Scheduled(BillingMode.PAID, at)
    )
    clock.now = at
    assert await billing.status() == BillingStatus(BillingMode.PAID)
    # 之後再排程，要從已經生效的模式開始算
    back = at + timedelta(days=1)
    await billing.schedule(BillingMode.TRIAL, back, actor_id=DEV, reason=None)
    assert (await billing.status()).mode is BillingMode.PAID


@pytest.mark.usefixtures("tiers")
async def test_switch_cancels_schedule(billing: Billing, clock: Clock) -> None:
    at = NOW + timedelta(days=1)
    await billing.schedule(BillingMode.PAID, at, actor_id=DEV, reason=None)
    await billing.switch(BillingMode.TRIAL, actor_id=DEV, reason=None)
    clock.now = at
    assert await billing.status() == BillingStatus(BillingMode.TRIAL)


@pytest.mark.usefixtures("tiers")
async def test_schedule_must_be_in_the_future(billing: Billing) -> None:
    with pytest.raises(ValueError, match="現在之後"):
        await billing.schedule(BillingMode.PAID, NOW, actor_id=DEV, reason=None)


async def test_paid_needs_a_tier(billing: Billing) -> None:
    with pytest.raises(ValueError, match="先建立等級"):
        await billing.switch(BillingMode.PAID, actor_id=DEV, reason=None)
    with pytest.raises(ValueError, match="先建立等級"):
        await billing.schedule(BillingMode.PAID, NOW + timedelta(days=1), actor_id=DEV, reason=None)
    assert await billing.status() == BillingStatus(BillingMode.TRIAL)


@pytest.mark.parametrize("value", [{"mode": "free", "next": None}, {"mode": "paid"}, "paid"])
async def test_unreadable_mode_is_not_trial(
    billing: Billing, db_sessions: Sessions, value: Any
) -> None:
    async with db_sessions.begin() as session:
        session.add(RuntimeSetting(key=BILLING_MODE, value=value, updated_by=1, updated_at=NOW))
    with pytest.raises((KeyError, TypeError, ValueError)):
        await billing.status()


# ── 等級 ──


async def test_first_tier_becomes_default(billing: Billing) -> None:
    assert (await billing.save_tier(PLUS, actor_id=DEV)).is_default


@pytest.mark.usefixtures("tiers")
async def test_exactly_one_default(billing: Billing, db_sessions: Sessions) -> None:
    before = len(await _actions(db_sessions))
    await billing.save_tier(FREE, actor_id=DEV)  # 沒有變更：不寫稽核
    assert len(await _actions(db_sessions)) == before
    with pytest.raises(ValueError, match="取消預設"):
        await billing.save_tier(TierInfo("free", "免費", 0, 20, False), actor_id=DEV)
    await billing.save_tier(TierInfo("plus", "進階", 10, 100, True), actor_id=DEV)
    assert [(t.id, t.is_default) for t in await billing.tiers()] == [
        ("free", False),
        ("plus", True),
        ("pro", False),
    ]


async def test_negative_points_rejected(billing: Billing) -> None:
    with pytest.raises(ValueError, match="不能小於 0"):
        await billing.save_tier(TierInfo("x", "x", 0, -1, True), actor_id=DEV)


@pytest.mark.usefixtures("tiers")
async def test_delete_tier_rules(billing: Billing, db_sessions: Sessions, clock: Clock) -> None:
    with pytest.raises(ValueError, match="預設等級"):
        await billing.delete_tier("free", actor_id=DEV)

    until = NOW + timedelta(days=1)
    await billing.grant("user", USER, "plus", actor_id=DEV, expires_at=until)
    with pytest.raises(ValueError, match="還有授予"):
        await billing.delete_tier("plus", actor_id=DEV)
    clock.now = until  # 過期的授予跟著刪掉，不擋
    await billing.delete_tier("plus", actor_id=DEV)

    async with db_sessions.begin() as session:
        session.add(Provider(id=1, name="p", adapter="openai_chat", base_url="https://x"))
        await session.flush()
        session.add(
            Model(provider_id=1, model_id="m", display_name="m", kind="chat", min_tier="pro")
        )
    with pytest.raises(ValueError, match="有模型要求"):
        await billing.delete_tier("pro", actor_id=DEV)
    assert [t.id for t in await billing.tiers()] == ["free", "pro"]


# ── 使用者的等級 ──


async def test_no_tiers_is_an_error(billing: Billing) -> None:
    with pytest.raises(LookupError):
        await billing.tier_of(USER, None, ())


@pytest.mark.usefixtures("tiers")
async def test_highest_grant_wins(billing: Billing, clock: Clock) -> None:
    assert await billing.tier_of(USER, GUILD, (ROLE,)) == FREE
    await billing.grant("guild", GUILD, "plus", actor_id=DEV)
    assert await billing.tier_of(USER, GUILD, ()) == PLUS
    assert await billing.tier_of(USER, None, ()) == FREE  # 私訊：伺服器的授予不算

    until = NOW + timedelta(hours=1)
    await billing.grant("role", ROLE, "pro", actor_id=DEV, guild_id=GUILD, expires_at=until)
    assert await billing.tier_of(USER, GUILD, (99, ROLE)) == PRO
    clock.now = until  # 剛好到期就不算
    assert await billing.tier_of(USER, GUILD, (99, ROLE)) == PLUS


@pytest.mark.usefixtures("tiers")
async def test_same_id_of_another_type_does_not_match(billing: Billing) -> None:
    await billing.grant("guild", USER, "pro", actor_id=DEV)
    assert await billing.tier_of(USER, GUILD, ()) == FREE


@pytest.mark.usefixtures("tiers")
async def test_grant_again_updates_expiry(billing: Billing, db_sessions: Sessions) -> None:
    until = NOW + timedelta(days=3)
    await billing.grant("user", USER, "plus", actor_id=DEV)
    await billing.grant("user", USER, "plus", actor_id=DEV, expires_at=until)
    await billing.grant("user", USER, "plus", actor_id=DEV, expires_at=until)  # 沒有變更
    [grant] = await billing.grants()
    assert (grant.target_id, grant.tier_id, grant.expires_at) == (USER, "plus", until)
    await billing.revoke(grant.id, actor_id=DEV)
    await billing.revoke(grant.id, actor_id=DEV)
    assert await billing.grants() == []
    assert await billing.tier_of(USER, None, ()) == FREE
    assert (await _actions(db_sessions))[3:] == ["tier.grant", "tier.grant", "tier.revoke"]


@pytest.mark.usefixtures("tiers")
async def test_grant_rejects_unknown_tier_and_past_expiry(billing: Billing) -> None:
    with pytest.raises(ValueError, match="沒有這個等級"):
        await billing.grant("user", USER, "nope", actor_id=DEV)
    with pytest.raises(ValueError, match="現在之後"):
        await billing.grant("user", USER, "plus", actor_id=DEV, expires_at=NOW)
    assert await billing.grants() == []


# ── 告知一次 ──


async def _explain(billing: Billing, guild_id: int | None = GUILD) -> str | None:
    """和回合一樣：取得說明、顯示、記成看過。"""
    roles = (ROLE,) if guild_id == GUILD else ()
    tier = await billing.tier_of(USER, guild_id, roles)
    note = await billing.explanation(USER, guild_id, roles, tier)
    if note is None:
        return None
    await billing.explained(USER, note.at)
    return note.text.splitlines()[0]


@pytest.mark.usefixtures("tiers")
async def test_paid_mode_is_explained_once(billing: Billing) -> None:
    assert await _explain(billing) == "現在是正式計費：你的等級是「免費」，每天 20 點"
    assert await _explain(billing) is None
    await billing.forget_explained(USER)
    assert await _explain(billing) is not None


@pytest.mark.usefixtures("tiers")
async def test_expiry_is_explained_once(billing: Billing, clock: Clock) -> None:
    until = NOW + timedelta(days=1)
    await billing.grant("user", USER, "pro", actor_id=DEV, expires_at=until)
    assert await _explain(billing) == "現在是正式計費：你的等級是「專業」，點數不限"
    clock.now = until - timedelta(seconds=1)
    assert await _explain(billing) is None
    clock.now = until
    assert await _explain(billing) == "你的「專業」等級已到期，現在是「免費」，每天 20 點"
    assert await _explain(billing) is None


@pytest.mark.usefixtures("tiers")
async def test_changing_place_is_not_expiry(billing: Billing, clock: Clock) -> None:
    """角色的授予在私訊不算：來回使用不會誤報到期；真的到期後，回到那個伺服器才說明。"""
    until = NOW + timedelta(days=1)
    await billing.grant("role", ROLE, "plus", actor_id=DEV, guild_id=GUILD, expires_at=until)
    assert await _explain(billing) == "現在是正式計費：你的等級是「進階」，每天 100 點"
    clock.now = NOW + timedelta(hours=1)
    assert await _explain(billing, None) is None
    assert await _explain(billing) is None
    clock.now = until
    assert await _explain(billing, None) is None
    assert await _explain(billing) == "你的「進階」等級已到期，現在是「免費」，每天 20 點"


@pytest.mark.usefixtures("tiers")
async def test_expiry_without_effect_is_silent(billing: Billing, clock: Clock) -> None:
    until = NOW + timedelta(days=1)
    await billing.grant("user", USER, "plus", actor_id=DEV, expires_at=until)
    await billing.grant("guild", GUILD, "pro", actor_id=DEV)
    await _explain(billing)
    clock.now = until
    assert await _explain(billing) is None


@pytest.mark.usefixtures("tiers")
async def test_late_finish_does_not_repeat_expiry(billing: Billing, clock: Clock) -> None:
    """先開始、後完成的任務不會把時間改回到期之前。"""
    until = NOW + timedelta(days=1)
    await billing.grant("user", USER, "plus", actor_id=DEV, expires_at=until)
    await _explain(billing)
    clock.now = until
    assert await _explain(billing) is not None
    await billing.explained(USER, NOW)
    assert await _explain(billing) is None


@pytest.mark.usefixtures("tiers")
async def test_explaining_keeps_user_settings(billing: Billing, db_sessions: Sessions) -> None:
    profiles = ProfileStore(db_sessions)
    await profiles.update(USER, city="台北")
    await _explain(billing)
    assert (await profiles.get(USER)).city == "台北"
    await profiles.update(USER, city=None)
    assert await _explain(billing) is None
