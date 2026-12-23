"""計費模式與等級（05 §4、P3-7 PR A、#318）。"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.billing import (
    BILLING_MODE,
    CARDS_NEED_PAID,
    MAX_BANNER,
    NO_CARD,
    NOTHING_TO_RESET,
    RESET_NEEDS_PAID,
    Allowance,
    Billing,
    BillingMode,
    BillingStatus,
    Scheduled,
    limits_text,
    period_bounds,
)
from shield_ai.memory.profile import ProfileStore
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import AuditRepo
from shield_ai.storage.campaigns import CampaignInfo, CampaignRepo, CampaignStats
from shield_ai.storage.models import Campaign, CampaignClaim, Model, Provider, RuntimeSetting
from shield_ai.storage.resets import ResetRepo
from shield_ai.storage.tiers import TierInfo, TierRepo
from shield_ai.storage.usage import UsageRecord, UsageRepo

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
        AccessRepo(db_sessions),
        TierRepo(db_sessions),
        UsageRepo(db_sessions),
        CampaignRepo(db_sessions),
        ResetRepo(db_sessions),
        clock=clock,
    )


@pytest.fixture
async def paid(billing: Billing, tiers: None) -> None:
    await billing.switch(BillingMode.PAID, actor_id=DEV, reason=None)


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
    allowance = await billing.allowance(USER, guild_id, roles)
    assert allowance is not None
    note = await billing.explanation(USER, guild_id, roles, allowance)
    if note is None:
        return None
    await billing.explained(USER, note.at)
    return note.text.splitlines()[0]


@pytest.mark.usefixtures("paid")
async def test_paid_mode_is_explained_once(billing: Billing) -> None:
    assert await _explain(billing) == "現在是正式計費：你的等級是「免費」，每天 20 點"
    assert await _explain(billing) is None
    await billing.forget_explained(USER)
    assert await _explain(billing) is not None


@pytest.mark.usefixtures("paid")
async def test_expiry_is_explained_once(billing: Billing, clock: Clock) -> None:
    until = NOW + timedelta(days=1)
    await billing.grant("user", USER, "pro", actor_id=DEV, expires_at=until)
    assert await _explain(billing) == "現在是正式計費：你的等級是「專業」，點數不限"
    clock.now = until - timedelta(seconds=1)
    assert await _explain(billing) is None
    clock.now = until
    assert await _explain(billing) == "你的「專業」等級已到期，現在是「免費」，每天 20 點"
    assert await _explain(billing) is None


@pytest.mark.usefixtures("paid")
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


@pytest.mark.usefixtures("paid")
async def test_expiry_without_effect_is_silent(billing: Billing, clock: Clock) -> None:
    until = NOW + timedelta(days=1)
    await billing.grant("user", USER, "plus", actor_id=DEV, expires_at=until)
    await billing.grant("guild", GUILD, "pro", actor_id=DEV)
    await _explain(billing)
    clock.now = until
    assert await _explain(billing) is None


@pytest.mark.usefixtures("paid")
async def test_late_finish_does_not_repeat_expiry(billing: Billing, clock: Clock) -> None:
    """先開始、後完成的任務不會把時間改回到期之前。"""
    until = NOW + timedelta(days=1)
    await billing.grant("user", USER, "plus", actor_id=DEV, expires_at=until)
    await _explain(billing)
    clock.now = until
    assert await _explain(billing) is not None
    await billing.explained(USER, NOW)
    assert await _explain(billing) is None


@pytest.mark.usefixtures("paid")
async def test_explaining_keeps_user_settings(billing: Billing, db_sessions: Sessions) -> None:
    profiles = ProfileStore(db_sessions)
    await profiles.update(USER, city="台北")
    await _explain(billing)
    assert (await profiles.get(USER)).city == "台北"
    await profiles.update(USER, city=None)
    assert await _explain(billing) is None


# ── 試用活動 ──

ENDS = NOW + timedelta(days=7)


async def campaign(db: Sessions, benefit: str, amount: int | None = None, **values: Any) -> int:
    defaults: dict[str, Any] = {
        "name": "歲末",
        "scope": "all",
        "starts_at": NOW,
        "ends_at": ENDS,
        "max_users": 0,
        "enabled": True,
    }
    async with db.begin() as session:
        row = Campaign(benefit=benefit, amount=amount, **(defaults | values))
        session.add(row)
        await session.flush()
        return row.id


async def allowed(
    billing: Billing, user: int = USER, guild: int | None = GUILD, roles: tuple[int, ...] = (ROLE,)
) -> Allowance:
    result = await billing.allowance(user, guild, roles)
    assert result is not None
    return result


async def claimed(db: Sessions) -> int:
    async with db() as session:
        return await session.scalar(select(func.count()).select_from(CampaignClaim)) or 0


@pytest.mark.usefixtures("paid")
async def test_benefits_take_the_best_of_each_kind(
    billing: Billing, db_sessions: Sessions, clock: Clock
) -> None:
    await campaign(db_sessions, "tier", tier_id="plus")
    for bonus in (10, 30):
        await campaign(db_sessions, "points_bonus", bonus)
    for discount in (50, 20):
        await campaign(db_sessions, "multiplier_discount", discount)
    now = await allowed(billing)
    assert (now.tier, now.tiers) == (PLUS, ("free", "plus"))
    assert (now.points, now.discount) == (130, 50)
    assert (now.cost(1), now.cost(0.7)) == (5, 4)  # ×1 打折後真的扣得比較少
    assert now.affords(1300) and not now.affords(1301)
    clock.now = ENDS
    now = await allowed(billing)
    assert (now.tier, now.points, now.cost(1)) == (FREE, 20, 10)


@pytest.mark.usefixtures("paid")
async def test_higher_grant_and_unlimited_points_are_kept(
    billing: Billing, db_sessions: Sessions
) -> None:
    await campaign(db_sessions, "tier", tier_id="plus")
    await campaign(db_sessions, "points_bonus", 10)
    await billing.grant("user", USER, "pro", actor_id=DEV)
    now = await allowed(billing)
    assert now.tier == PRO and now.points == 0 and now.affords(10**6)


@pytest.mark.usefixtures("paid")
@pytest.mark.parametrize(
    "values",
    [
        {"enabled": False},
        {"starts_at": NOW + timedelta(seconds=1)},
        {"ends_at": NOW},
        {"scope": "guild", "scope_id": GUILD + 1},
        {"scope": "role", "scope_id": ROLE + 1},
    ],
)
async def test_not_claimable(
    billing: Billing, db_sessions: Sessions, values: dict[str, Any]
) -> None:
    await campaign(db_sessions, "points_bonus", 10, **values)
    assert (await allowed(billing)).bonus == 0 and await claimed(db_sessions) == 0


@pytest.mark.usefixtures("paid")
@pytest.mark.parametrize(("scope", "scope_id"), [("guild", GUILD), ("role", ROLE)])
async def test_claim_follows_the_user(
    billing: Billing, db_sessions: Sessions, scope: str, scope_id: int
) -> None:
    """私訊沒有資格時不能領；在那個伺服器領了之後到處都算，活動停用也不受影響。"""
    key = await campaign(db_sessions, "points_bonus", 10, scope=scope, scope_id=scope_id)
    assert (await allowed(billing, guild=None, roles=())).bonus == 0
    assert (await allowed(billing)).bonus == 10
    async with db_sessions.begin() as session:
        row = await session.get(Campaign, key)
        assert row is not None
        row.enabled = False
    assert (await allowed(billing, guild=None, roles=())).bonus == 10
    assert (await allowed(billing, user=USER + 1)).bonus == 0


@pytest.mark.usefixtures("paid")
async def test_new_users_only(billing: Billing, db_sessions: Sessions) -> None:
    await campaign(db_sessions, "points_bonus", 10, scope="new_users", new_user_days=7)
    for user, days in ((1, 6), (2, 7)):
        at = NOW - timedelta(days=days)
        await UsageRepo(db_sessions).add(
            UsageRecord(user, None, "s", "m", "chat", 0, 0, 0, 0, 0.0, at)
        )
    assert [(await allowed(billing, user=u)).bonus for u in (1, 2, 3)] == [10, 0, 10]


@pytest.mark.usefixtures("paid")
async def test_places_are_limited(billing: Billing, db_sessions: Sessions) -> None:
    await campaign(db_sessions, "points_bonus", 10, max_users=3)
    results = await asyncio.gather(*(allowed(billing, user=u) for u in range(1, 9)))
    assert sorted(r.bonus for r in results) == [0] * 5 + [10] * 3
    # 每人只有一筆，名額滿了之後原本領到的人照樣有
    results = await asyncio.gather(*(allowed(billing, user=u) for u in range(1, 9)))
    assert sum(r.bonus for r in results) == 30 and await claimed(db_sessions) == 3


@pytest.mark.usefixtures("paid")
async def test_claim_checks_places_when_writing(billing: Billing, db_sessions: Sessions) -> None:
    """兩個人都先看到最後一個名額，也只有一個人領得到。"""
    key = await campaign(db_sessions, "points_bonus", 10, max_users=1)
    repo = CampaignRepo(db_sessions)
    for user in (1, 2):
        assert await repo.claimable(user, None, (), NOW)
    for user in (1, 1, 2):
        await repo.claim(key, user, NOW)
    assert await claimed(db_sessions) == 1


@pytest.mark.usefixtures("tiers")
async def test_trial_mode_does_not_claim(billing: Billing, db_sessions: Sessions) -> None:
    await campaign(db_sessions, "points_bonus", 10)
    assert await billing.allowance(USER, GUILD, ()) is None and await claimed(db_sessions) == 0


@pytest.mark.usefixtures("paid")
async def test_campaign_end_is_explained_once(
    billing: Billing, db_sessions: Sessions, clock: Clock
) -> None:
    await campaign(db_sessions, "points_bonus", 10)
    assert await _explain(billing) == "現在是正式計費：你的等級是「免費」，每天 30 點"
    clock.now = ENDS
    assert await _explain(billing) == "「歲末」活動已結束，現在是「免費」，每天 20 點"
    assert await _explain(billing) is None


@pytest.mark.usefixtures("paid")
async def test_campaign_end_is_silent_when_nothing_is_lost(
    billing: Billing, db_sessions: Sessions, clock: Clock
) -> None:
    await campaign(db_sessions, "points_bonus", 10)
    await campaign(db_sessions, "points_bonus", 10, ends_at=ENDS + timedelta(days=10))
    await _explain(billing)
    clock.now = ENDS
    assert await _explain(billing) is None


@pytest.mark.usefixtures("tiers")
async def test_tier_in_a_running_campaign_cannot_be_deleted(
    billing: Billing, db_sessions: Sessions, clock: Clock
) -> None:
    await campaign(db_sessions, "tier", tier_id="plus")
    with pytest.raises(ValueError, match="試用活動"):
        await billing.delete_tier("plus", actor_id=DEV)
    clock.now = ENDS
    await billing.delete_tier("plus", actor_id=DEV)
    assert [t.id for t in await billing.tiers()] == ["free", "pro"]


# ── 週期與短時間上限（#464）──


@pytest.mark.parametrize(
    ("period", "now", "start", "end"),
    [
        # 台灣時間 12-22（二）12:00
        ("day", NOW, "2026-12-22", "2026-12-23"),
        ("week", NOW, "2026-12-21", "2026-12-28"),
        ("month", NOW, "2026-12-01", "2027-01-01"),
        # UTC 還是 12-27（日），台灣已經是週一
        ("week", datetime(2026, 12, 27, 16, tzinfo=UTC), "2026-12-28", "2027-01-04"),
        ("month", datetime(2026, 12, 31, 16, tzinfo=UTC), "2027-01-01", "2027-02-01"),
        ("month", datetime(2027, 1, 31, 15, 59, tzinfo=UTC), "2027-01-01", "2027-02-01"),
    ],
)
def test_period_bounds(period: str, now: datetime, start: str, end: str) -> None:
    got = [f"{at:%Y-%m-%d %H:%M %z}" for at in period_bounds(period, now)]
    assert got == [f"{start} 00:00 +0800", f"{end} 00:00 +0800"]


def test_limits_text() -> None:
    assert limits_text(FREE) == "每天 20 點" and limits_text(PRO) == "點數不限"
    both = replace(PLUS, period="week", window_points=20, window_hours=5)
    assert limits_text(both, bonus=10) == "每週 110 點、每 5 小時最多 20 點"
    assert limits_text(replace(both, points=0)) == "每 5 小時最多 20 點"


@pytest.mark.usefixtures("paid")
async def test_weekly_points_carry_over_midnight(
    billing: Billing, db_sessions: Sessions, clock: Clock
) -> None:
    await billing.save_tier(replace(FREE, period="week"), actor_id=DEV)
    await spend(db_sessions, NOW - timedelta(days=2))  # 上週日
    await spend(db_sessions, NOW - timedelta(days=1))  # 這週一
    now = await allowed(billing)
    assert (now.used, now.left) == (150, 50)
    clock.now = NOW + timedelta(days=6)  # 下週一
    assert await used(billing) == 0


@pytest.mark.usefixtures("paid")
async def test_window_starts_at_first_use_and_then_resets_entirely(
    billing: Billing, db_sessions: Sessions, clock: Clock
) -> None:
    await billing.save_tier(replace(FREE, points=100, window_points=20, window_hours=5), actor_id=1)
    start = clock.now = NOW + timedelta(hours=10)  # 台灣時間 22:00：視窗跨過午夜
    now = await allowed(billing)
    assert (now.window_ends, now.left) == (None, 200)
    await billing.use(USER, now)
    await spend(db_sessions, start)
    clock.now = start + timedelta(hours=3)
    now = await allowed(billing)
    # 新的一天：每天的點數重新計算，短時間的還沒
    assert (now.used, now.window_used, now.left) == (0, 150, 50)
    assert now.window_ends == start + timedelta(hours=5)
    assert now.recovers_at(60) == now.window_ends and now.answers(1) == 5
    await billing.use(USER, now)  # 進行中的視窗不會往後延
    clock.now = start + timedelta(hours=5)
    now = await allowed(billing)
    assert (now.window_ends, now.window_used, now.left) == (None, 0, 200)


@pytest.mark.usefixtures("paid")
async def test_reset_clears_the_window_too(
    billing: Billing, db_sessions: Sessions, clock: Clock
) -> None:
    await billing.save_tier(replace(FREE, points=100, window_points=20, window_hours=5), actor_id=1)
    clock.now = NOW + timedelta(hours=10)
    await billing.use(USER, await allowed(billing))
    await spend(db_sessions, clock.now)
    await billing.give_cards(USER, 2, days=None, actor_id=DEV, reason=None)
    clock.now += timedelta(hours=3)  # 過了午夜：今天還沒扣，但短時間的視窗扣過，卡片有用
    first, second = await billing.cards(USER)
    await billing.use_card(USER, GUILD, (), first.id)
    now = await allowed(billing)
    assert (now.window_ends, now.left) == (None, 200)
    with pytest.raises(ValueError, match=NOTHING_TO_RESET):
        await billing.use_card(USER, GUILD, (), second.id)


def test_recovery_waits_for_every_short_limit() -> None:
    day, window = NOW + timedelta(hours=12), NOW + timedelta(hours=2)
    tier = replace(FREE, window_points=10, window_hours=5)
    now = Allowance(tier, ("free",), 195, renews_at=day, window_used=95, window_ends=window)
    assert now.recovers_at(10) == day  # 兩個都不夠：等比較晚的
    assert replace(now, used=0).recovers_at(10) == window
    assert replace(now, used=0).recovers_at(101) is None  # 上限比一次還小，等也沒用


@pytest.mark.parametrize(
    "changed",
    [
        {"period": "year"},
        {"window_points": 5},
        {"window_hours": 5},
        {"window_points": -1, "window_hours": 5},
        {"window_points": 5, "window_hours": 24 * 7 + 1},
    ],
)
async def test_invalid_limits_are_rejected(billing: Billing, changed: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=r"週期|短時間"):
        await billing.save_tier(replace(FREE, **changed), actor_id=DEV)


@pytest.mark.usefixtures("paid")
async def test_looking_does_not_claim(billing: Billing, db_sessions: Sessions) -> None:
    await campaign(db_sessions, "points_bonus", 100)
    seen = await billing.allowance(USER, None, (), claim=False)
    assert seen is not None and seen.points == 20
    assert (await allowed(billing)).points == 120


# ── 重置 ──


async def spend(db: Sessions, at: datetime, user: int = USER, session: str = "s") -> None:
    """一個扣 15 點的回合。"""
    await UsageRepo(db).add(
        UsageRecord(user, None, session, "m", "chat", 0, 0, 0, 0, 0.5, at, points=150)
    )


async def used(billing: Billing, user: int = USER) -> int:
    return (await allowed(billing, user=user)).used


@pytest.mark.usefixtures("paid")
async def test_reset_clears_points(billing: Billing, db_sessions: Sessions, clock: Clock) -> None:
    usage = UsageRepo(db_sessions)
    for user in (USER, USER + 1):
        await spend(db_sessions, NOW, user, f"s{user}")
    clock.now += timedelta(minutes=1)
    await billing.reset(USER, actor_id=DEV, reason="補償")
    assert await used(billing) == 0
    # 別人與費用不受影響
    assert await used(billing, USER + 1) == 150
    assert await usage.cost_since(NOW - timedelta(days=1)) == 1.0
    [row] = await AuditRepo(db_sessions).recent(1)
    assert (row.actor_id, row.action, row.target, row.reason) == (
        DEV,
        "usage.reset",
        f"user:{USER}",
        "補償",
    )
    # 重置之後的用量照樣算
    await spend(db_sessions, clock.now + timedelta(minutes=1), session="later")
    assert await used(billing) == 150


@pytest.mark.usefixtures("paid")
async def test_reset_everyone(billing: Billing, db_sessions: Sessions, clock: Clock) -> None:
    for user in (1, 2):
        await spend(db_sessions, NOW, user)
    clock.now += timedelta(minutes=1)
    await billing.reset(None, actor_id=DEV, reason=None)
    assert [await used(billing, u) for u in (1, 2)] == [0, 0]
    assert (await AuditRepo(db_sessions).recent(1))[0].target == "all"
    # 昨天的重置不會讓今天多算昨天的用量
    clock.now = NOW + timedelta(days=1)
    await spend(db_sessions, clock.now, 1)
    assert await used(billing, 1) == 150


@pytest.mark.usefixtures("paid")
async def test_card_resets_once(billing: Billing, db_sessions: Sessions, clock: Clock) -> None:
    await billing.give_cards(USER, 3, days=None, actor_id=DEV, reason=None)
    cards = await billing.cards(USER)
    assert len(cards) == 3
    with pytest.raises(ValueError, match=NOTHING_TO_RESET):
        await billing.use_card(USER, GUILD, (), cards[0].id)
    assert len(await billing.cards(USER)) == 3  # 沒有東西可以重置時不會少一張
    await spend(db_sessions, NOW)
    clock.now += timedelta(minutes=1)
    with pytest.raises(ValueError, match=NO_CARD):
        await billing.use_card(USER + 1, GUILD, (), cards[0].id)  # 不能用別人的卡
    results = await asyncio.gather(
        *(billing.use_card(USER, GUILD, (), c.id) for c in (cards[0], *cards)),
        return_exceptions=True,
    )
    assert sum(r is None for r in results) == 1  # 同時用很多張，只會用掉一張
    assert len(await billing.cards(USER)) == 2 and await used(billing) == 0


@pytest.mark.usefixtures("paid")
async def test_cards_expire_and_soonest_is_first(billing: Billing, clock: Clock) -> None:
    for days in (None, 5, 2):
        await billing.give_cards(USER, 1, days=days, actor_id=DEV, reason=None)
    expiry = [c.expires_at for c in await billing.cards(USER)]
    assert expiry == [NOW + timedelta(days=2), NOW + timedelta(days=5), None]
    soonest = (await billing.cards(USER))[0]
    clock.now = NOW + timedelta(days=2)
    assert len(await billing.cards(USER)) == 2
    with pytest.raises(ValueError, match=NO_CARD):
        await billing.use_card(USER, GUILD, (), soonest.id)


@pytest.mark.parametrize(("count", "days"), [(0, None), (101, None), (1, 0)])
async def test_invalid_cards_are_rejected(billing: Billing, count: int, days: int | None) -> None:
    with pytest.raises(ValueError):
        await billing.give_cards(USER, count, days=days, actor_id=DEV, reason=None)
    assert await billing.cards(USER) == []


async def test_nothing_to_reset_in_trial(billing: Billing, db_sessions: Sessions) -> None:
    for user in (USER, None):
        with pytest.raises(ValueError, match=RESET_NEEDS_PAID):
            await billing.reset(user, actor_id=DEV, reason=None)
    assert "usage.reset" not in await _actions(db_sessions)


@pytest.mark.usefixtures("paid")
async def test_card_is_kept_when_only_free_models_were_used(
    billing: Billing, db_sessions: Sessions, clock: Clock
) -> None:
    await billing.give_cards(USER, 1, days=None, actor_id=DEV, reason=None)
    await UsageRepo(db_sessions).add(
        UsageRecord(USER, None, "s", "m", "chat", 0, 0, 0, 0, 0.5, NOW, points=0)
    )
    clock.now += timedelta(minutes=1)
    [card] = await billing.cards(USER)
    with pytest.raises(ValueError, match=NOTHING_TO_RESET):
        await billing.use_card(USER, GUILD, (), card.id)
    assert len(await billing.cards(USER)) == 1


@pytest.mark.parametrize(
    ("points", "used", "multiplier", "discount", "answers"),
    [
        (20, 0, 2, 0, 10),
        (20, 15, 2, 0, 9),  # 剩 18.5 點，不滿一次的不算
        (20, 185, 2, 0, 0),
        (20, 999, 1, 0, 0),  # 等級調低後用超過
        (20, 0, 2, 50, 20),
        (20, 200, 0, 0, None),  # 不扣點的模型
        (0, 999, 5, 0, None),  # 點數不限的等級
    ],
)
def test_answers_left(
    points: int, used: int, multiplier: float, discount: int, answers: int | None
) -> None:
    now = Allowance(replace(FREE, points=points), ("free",), used, discount=discount)
    assert now.answers(multiplier) == answers
    assert now.affords(now.cost(multiplier)) is (answers is None or answers > 0)


async def test_cards_are_kept_in_trial(billing: Billing, db_sessions: Sessions) -> None:
    await billing.give_cards(USER, 1, days=None, actor_id=DEV, reason=None)
    await spend(db_sessions, NOW)
    [card] = await billing.cards(USER)
    with pytest.raises(ValueError, match=CARDS_NEED_PAID):
        await billing.use_card(USER, GUILD, (), card.id)
    assert len(await billing.cards(USER)) == 1


@pytest.mark.usefixtures("paid")
async def test_campaign_gives_cards_once(
    billing: Billing, db_sessions: Sessions, clock: Clock
) -> None:
    await campaign(db_sessions, "reset_card", 2, card_days=10, max_users=1)
    for user in (USER, USER, USER + 1):
        await allowed(billing, user=user)
    assert [c.expires_at for c in await billing.cards(USER)] == [NOW + timedelta(days=10)] * 2
    assert await billing.cards(USER + 1) == []
    # 活動結束後卡片還在，也不會說失去了什麼
    await _explain(billing)
    clock.now = ENDS
    assert await _explain(billing) is None and len(await billing.cards(USER)) == 2


# ── 活動管理 ──

INFO = CampaignInfo("歲末", NOW, ENDS, benefit="points_bonus", amount=10)


@pytest.mark.parametrize(
    "changed",
    [
        {"name": ""},
        {"ends_at": NOW},
        {"starts_at": NOW + timedelta(days=9)},
        {"banner_text": "字" * (MAX_BANNER + 1)},
        {"banner_text": "兩\n行"},
        {"max_users": -1},
        {"scope": "guild"},
        {"scope": "new_users", "new_user_days": 0},
        {"scope": "別的"},
        {"benefit": ""},
        {"benefit": "tier"},
        {"benefit": "tier", "tier_id": "沒有"},
        {"amount": 0},
        {"benefit": "multiplier_discount", "amount": 100},
        {"benefit": "reset_card", "amount": 101},
        {"benefit": "reset_card", "amount": 1, "card_days": 0},
    ],
)
async def test_rules_are_checked_on_the_server(billing: Billing, changed: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        await billing.save_campaign(replace(INFO, **changed), actor_id=DEV)
    assert await billing.campaigns(9) == []


@pytest.mark.usefixtures("paid")
async def test_claimed_offer_cannot_change(billing: Billing, db_sessions: Sessions) -> None:
    key = await billing.save_campaign(INFO, actor_id=DEV)
    saved = replace(INFO, id=key)
    await billing.save_campaign(replace(saved, amount=20), actor_id=DEV)
    assert (await allowed(billing)).bonus == 20
    for changed in ({"amount": 30}, {"benefit": "reset_card"}, {"benefit": "tier"}):
        info = replace(saved, tier_id="plus", **changed)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="已經有人領取"):
            await billing.save_campaign(info, actor_id=DEV)
    # 延長活動只影響之後領的人
    later = ENDS + timedelta(days=5)
    await billing.save_campaign(replace(saved, amount=20, ends_at=later), actor_id=DEV)
    await allowed(billing, user=USER + 1)
    async with db_sessions() as session:
        ends = await session.scalars(select(CampaignClaim.expires_at).order_by("user_id"))
        assert list(ends) == [ENDS, later]
    # 沒有變更時不寫稽核
    before = len(await _actions(db_sessions))
    await billing.save_campaign(replace(saved, amount=20, ends_at=later), actor_id=DEV)
    assert len(await _actions(db_sessions)) == before


@pytest.mark.usefixtures("paid")
async def test_disabled_campaign_stays_disabled_after_edit(
    billing: Billing, db_sessions: Sessions
) -> None:
    key = await billing.save_campaign(INFO, actor_id=DEV)
    for _ in range(2):
        await billing.enable_campaign(key, False, actor_id=DEV)
    await billing.save_campaign(replace(INFO, id=key, name="改名"), actor_id=DEV)
    [info] = await billing.campaigns(5)
    assert (info.name, info.enabled) == ("改名", False) and (await allowed(billing)).bonus == 0
    assert (await _actions(db_sessions))[-3:] == ["campaign.set", "campaign.enable", "campaign.set"]


@pytest.mark.usefixtures("paid")
async def test_banners_of_claimed_campaigns(billing: Billing, clock: Clock) -> None:
    later = ENDS + timedelta(days=1)
    for info in (
        replace(INFO, ends_at=later, banner_text="晚結束"),
        replace(INFO, banner_text="早結束"),
        INFO,
        replace(INFO, scope="guild", scope_id=GUILD + 1, banner_text="別的伺服器"),
    ):
        await billing.save_campaign(info, actor_id=DEV)
    assert (await allowed(billing)).banners == ["早結束", "晚結束"]
    clock.now = later
    assert (await allowed(billing)).banners == []


@pytest.mark.usefixtures("paid")
async def test_ending_is_reminded_once(billing: Billing, clock: Clock) -> None:
    await billing.save_campaign(INFO, actor_id=DEV)
    await billing.save_campaign(replace(INFO, name="送卡", benefit="reset_card"), actor_id=DEV)
    await _explain(billing)
    clock.now = ENDS - timedelta(days=3, seconds=1)
    assert await _explain(billing) is None
    clock.now = ENDS - timedelta(days=3)
    assert await _explain(billing) == "「歲末」活動到 12/29 12:00 結束"
    assert await _explain(billing) is None
    clock.now = ENDS
    assert "「歲末」活動已結束" in (await _explain(billing) or "")


@pytest.mark.usefixtures("paid")
async def test_stats(billing: Billing, db_sessions: Sessions, clock: Clock) -> None:
    await spend(db_sessions, NOW - timedelta(days=1))  # 領取之前的不算
    await billing.save_campaign(INFO, actor_id=DEV)
    await billing.save_campaign(
        replace(INFO, name="沒人領", scope="role", scope_id=9), actor_id=DEV
    )
    for user in (1, 2, USER):
        await allowed(billing, user=user)
        await spend(db_sessions, NOW + timedelta(hours=1), user)
    for session in ("a", "b"):
        await spend(db_sessions, ENDS, USER, session)
    await UsageRepo(db_sessions).add(
        UsageRecord(1, None, "x", "m", "memory", 0, 0, 0, 0, 0.5, ENDS)
    )
    assert await CampaignRepo(db_sessions).stats(5) == [CampaignStats("歲末", ENDS, 3, 1, 1.5)]
