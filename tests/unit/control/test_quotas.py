from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.quotas import (
    DAILY_BUDGET,
    DAILY_TURNS,
    MONTHLY_BUDGET,
    RATE_KEYS,
    TOOL_KEYS,
    BudgetAlert,
    TrialQuota,
)
from shield_ai.storage import quotas as quotas_storage
from shield_ai.storage.audit import AuditRepo, Change
from shield_ai.storage.models import AuditLog
from shield_ai.storage.quotas import QuotaRepo
from shield_ai.storage.usage import UsageRecord, UsageRepo

# 台灣時間 2026-12-06 10:00
NOW = datetime(2026, 12, 6, 2, tzinfo=UTC)
DEV = 9
GUILD, OTHER_GUILD, CHANNEL, OTHER_CHANNEL = 100, 200, 300, 400

MakeQuota = Callable[..., TrialQuota]


def event(
    user: int, session: str, cost: float, at: datetime = NOW, guild: int | None = None
) -> UsageRecord:
    return UsageRecord(user, guild, session, "m", "chat", 1, 1, 0, 0, cost, at)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def make(usage_repo: UsageRepo, quota_repo: QuotaRepo) -> MakeQuota:
    def build(
        now: datetime = NOW,
        alerts: list[BudgetAlert] | None = None,
        monotonic: Clock | None = None,
        **kwargs: Any,
    ) -> TrialQuota:
        limits: dict[str, Any] = {
            "daily_turns_per_user": 2,
            "daily_budget_usd": 1.0,
            "monthly_budget_usd": 5.0,
            "rate_per_minute": {"user": 100, "channel": 100, "guild": 100},
            "daily_tool_uses": {"user": 100, "guild": 100},
        }
        limits.update(kwargs)
        return TrialQuota(
            usage_repo,
            quota_repo,
            clock=lambda: now,
            on_budget_warning=(alerts if alerts is not None else []).append,
            monotonic=monotonic or Clock(),
            **limits,
        )

    return build


async def test_allows_within_limits(usage_repo: UsageRepo, make: MakeQuota) -> None:
    await usage_repo.add(event(1, "a", 0.1))
    assert await make().check(1, GUILD, CHANNEL) is None


async def test_daily_turns_per_user(usage_repo: UsageRepo, make: MakeQuota) -> None:
    for session in ["a", "a", "b"]:  # 同一回合的多次呼叫只算一次
        await usage_repo.add(event(1, session, 0.01))
    refusal = await make().check(1, GUILD, CHANNEL)
    assert refusal is not None and "每日上限 2 次" in refusal
    assert await make().check(2, GUILD, CHANNEL) is None  # 別人不受影響


async def test_day_resets_at_taipei_midnight(usage_repo: UsageRepo, make: MakeQuota) -> None:
    # 台灣時間 12-05 23:30（UTC 15:30）用掉的，不算在 12-06
    yesterday = datetime(2026, 12, 5, 15, 30, tzinfo=UTC)
    for session in ["a", "b"]:
        await usage_repo.add(event(1, session, 0.6, at=yesterday))
    assert await make().check(1, GUILD, CHANNEL) is None
    # 台灣時間 12-06 00:10（UTC 12-05 16:10）就算今天
    await usage_repo.add(event(1, "c", 0.01, at=yesterday + timedelta(minutes=40)))
    await usage_repo.add(event(1, "d", 0.01, at=yesterday + timedelta(minutes=40)))
    assert await make().check(1, GUILD, CHANNEL) is not None


async def test_daily_budget(usage_repo: UsageRepo, make: MakeQuota) -> None:
    await usage_repo.add(event(2, "x", 1.0))
    refusal = await make().check(1, GUILD, CHANNEL)
    assert refusal is not None and "今天的服務額度" in refusal


async def test_monthly_budget(usage_repo: UsageRepo, make: MakeQuota) -> None:
    await usage_repo.add(event(2, "x", 5.0, at=NOW - timedelta(days=3)))
    refusal = await make().check(1, GUILD, CHANNEL)
    assert refusal is not None and "這個月" in refusal
    # 上個月的不算
    assert await make(now=NOW + timedelta(days=26)).check(1, GUILD, CHANNEL) is None


async def test_turns_today(usage_repo: UsageRepo, make: MakeQuota) -> None:
    await usage_repo.add(event(1, "old", 0.01, at=datetime(2026, 12, 5, 15, 30, tzinfo=UTC)))
    for session in ["a", "a", "b"]:
        await usage_repo.add(event(1, session, 0.01))
    assert await make().turns_today(1) == (2, 2)


async def test_daily_turns_zero_means_unlimited(usage_repo: UsageRepo, make: MakeQuota) -> None:
    for session in ["a", "b", "c"]:
        await usage_repo.add(event(1, session, 0.01))
    quota = make()
    assert await quota.check(1, GUILD, CHANNEL) is not None  # 預設上限 2 次
    await quota.set("user", 1, DAILY_TURNS, 0, actor_id=DEV, reason="測試人員")
    assert await quota.check(1, GUILD, CHANNEL) is None
    assert await quota.turns_today(1) == (3, 0)


# ── 執行期覆寫（quotas 資料表）──


async def test_user_override_of_daily_turns(usage_repo: UsageRepo, make: MakeQuota) -> None:
    quota = make()
    for session in ["a", "b"]:
        await usage_repo.add(event(1, session, 0.01))
        await usage_repo.add(event(2, session, 0.01))
    await quota.set("user", 1, DAILY_TURNS, 5, actor_id=DEV, reason="測試人員")
    assert await quota.check(1, GUILD, CHANNEL) is None
    assert await quota.check(2, GUILD, CHANNEL) is not None  # 別人照預設
    assert await quota.turns_today(1) == (2, 5)
    # 全域覆寫改所有人的預設，個別覆寫優先
    await quota.set("global", 0, DAILY_TURNS, 1, actor_id=DEV, reason=None)
    assert await quota.turns_today(2) == (2, 1)
    assert await quota.turns_today(1) == (2, 5)
    await quota.set("user", 1, DAILY_TURNS, None, actor_id=DEV, reason="結束")
    assert await quota.turns_today(1) == (2, 1)


async def test_global_budget_override(usage_repo: UsageRepo, make: MakeQuota) -> None:
    quota = make()
    await usage_repo.add(event(2, "x", 1.0))
    await quota.set("global", 0, DAILY_BUDGET, 2.0, actor_id=DEV, reason="活動")
    assert await quota.check(1, GUILD, CHANNEL) is None


async def test_global_spend(usage_repo: UsageRepo, make: MakeQuota) -> None:
    """`/admin` 首頁：今天、本月的全域花費（含伺服器的）與預算（全域覆寫 → 預設）。"""
    quota = make()
    await usage_repo.add(event(1, "a", 0.25))
    await usage_repo.add(event(2, "b", 0.5, guild=GUILD))
    # 台灣時間今天 00:00 前一秒（昨天）：只算進本月
    await usage_repo.add(event(1, "c", 2.0, at=datetime(2026, 12, 5, 15, 59, 59, tzinfo=UTC)))
    await usage_repo.add(event(1, "d", 9.0, at=datetime(2026, 11, 30, 15, tzinfo=UTC)))  # 上個月
    await quota.set("global", 0, MONTHLY_BUDGET, 20.0, actor_id=DEV, reason="活動")
    spend = await quota.global_spend()
    assert spend["daily"] == pytest.approx((0.75, 1.0))
    assert spend["monthly"] == pytest.approx((2.75, 20.0))


async def test_guild_budget(usage_repo: UsageRepo, make: MakeQuota) -> None:
    quota = make(daily_budget_usd=100.0, monthly_budget_usd=100.0)
    await usage_repo.add(event(2, "x", 0.5, guild=GUILD))
    await usage_repo.add(event(2, "y", 3.0, guild=OTHER_GUILD))
    # 沒設定伺服器預算就不限
    assert await quota.check(1, GUILD, CHANNEL) is None
    await quota.set("guild", GUILD, DAILY_BUDGET, 0.5, actor_id=DEV, reason=None)
    refusal = await quota.check(1, GUILD, CHANNEL)
    assert refusal is not None and "這個伺服器今天的額度" in refusal
    # 別的伺服器、私訊不受影響
    assert await quota.check(1, OTHER_GUILD, OTHER_CHANNEL) is None
    assert await quota.check(1, None, OTHER_CHANNEL) is None
    await quota.set("guild", GUILD, DAILY_BUDGET, None, actor_id=DEV, reason=None)
    await quota.set("guild", GUILD, MONTHLY_BUDGET, 0.5, actor_id=DEV, reason=None)
    refusal = await quota.check(1, GUILD, CHANNEL)
    assert refusal is not None and "這個伺服器這個月" in refusal


# ── 預算警示（80%）──


async def test_budget_warning_once_per_period(usage_repo: UsageRepo, make: MakeQuota) -> None:
    alerts: list[BudgetAlert] = []
    quota = make(alerts=alerts)
    await usage_repo.add(event(2, "x", 0.79))
    assert await quota.check(1, GUILD, CHANNEL) is None
    assert alerts == []
    await usage_repo.add(event(2, "y", 0.01))
    assert await quota.check(1, GUILD, CHANNEL) is None
    assert await quota.check(1, GUILD, CHANNEL) is None
    assert alerts == [BudgetAlert("global", 0, "daily", pytest.approx(0.8), 1.0)]  # type: ignore[arg-type]
    # 隔天重新計算：再到 80% 時再通知一次
    tomorrow = make(now=NOW + timedelta(days=1), alerts=alerts)
    await usage_repo.add(event(2, "z", 0.8, at=NOW + timedelta(days=1)))
    await tomorrow.check(1, GUILD, CHANNEL)
    assert [a.period for a in alerts] == ["daily", "daily"]


async def test_guild_budget_warning(usage_repo: UsageRepo, make: MakeQuota) -> None:
    alerts: list[BudgetAlert] = []
    quota = make(alerts=alerts, daily_budget_usd=100.0, monthly_budget_usd=100.0)
    await quota.set("guild", GUILD, MONTHLY_BUDGET, 1.0, actor_id=DEV, reason=None)
    await usage_repo.add(event(2, "x", 0.9, guild=GUILD))
    assert await quota.check(1, GUILD, CHANNEL) is None
    assert alerts == [BudgetAlert("guild", GUILD, "monthly", pytest.approx(0.9), 1.0)]  # type: ignore[arg-type]


async def test_no_warning_when_exhausted(usage_repo: UsageRepo, make: MakeQuota) -> None:
    # 100% 直接停止，不用再發 80% 的通知
    alerts: list[BudgetAlert] = []
    await usage_repo.add(event(2, "x", 1.0))
    assert await make(alerts=alerts).check(1, GUILD, CHANNEL) is not None
    assert alerts == []


# ── 速率限制（請求數 / 分鐘）──


async def test_user_rate_limit(make: MakeQuota) -> None:
    clock = Clock()
    quota = make(monotonic=clock, rate_per_minute={"user": 2, "channel": 100, "guild": 100})
    assert await quota.check(1, GUILD, CHANNEL) is None
    clock.now += 10
    assert await quota.check(1, GUILD, CHANNEL) is None
    clock.now += 10
    refusal = await quota.check(1, GUILD, CHANNEL)
    assert refusal == "你的請求太頻繁了，請 40 秒後再試。"
    assert await quota.check(2, GUILD, CHANNEL) is None  # 別人不受影響
    clock.now += 40  # 第一個請求滿 60 秒
    assert await quota.check(1, GUILD, CHANNEL) is None


async def test_channel_and_guild_rate_limit(make: MakeQuota) -> None:
    quota = make(rate_per_minute={"user": 100, "channel": 2, "guild": 3})
    assert await quota.check(1, GUILD, CHANNEL) is None
    assert await quota.check(2, GUILD, CHANNEL) is None
    refusal = await quota.check(3, GUILD, CHANNEL)
    assert refusal is not None and refusal.startswith("這個頻道")
    # 被擋下的不算：伺服器目前只用了 2 次
    assert await quota.check(3, GUILD, OTHER_CHANNEL) is None
    refusal = await quota.check(4, GUILD, OTHER_CHANNEL)
    assert refusal is not None and refusal.startswith("這個伺服器")
    # 私訊沒有伺服器層
    assert await quota.check(4, None, 999) is None


async def test_rate_limit_override(make: MakeQuota) -> None:
    quota = make(rate_per_minute={"user": 1, "channel": 100, "guild": 100})
    await quota.set("user", 1, RATE_KEYS["user"], 3, actor_id=DEV, reason=None)
    for _ in range(3):
        assert await quota.check(1, GUILD, CHANNEL) is None
    assert await quota.check(1, GUILD, CHANNEL) is not None
    assert await quota.check(2, GUILD, CHANNEL) is None
    assert await quota.check(2, GUILD, CHANNEL) is not None


async def test_rate_limit_zero_means_unlimited(make: MakeQuota) -> None:
    # 0 = 不限制：預設、全域覆寫、個別對象的覆寫都可以
    quota = make(rate_per_minute={"user": 0, "channel": 100, "guild": 100})
    for _ in range(10):
        assert await quota.check(1, GUILD, CHANNEL) is None
    limited = make(rate_per_minute={"user": 1, "channel": 100, "guild": 100})
    await limited.set("user", 1, RATE_KEYS["user"], 0, actor_id=DEV, reason="測試人員")
    for _ in range(3):
        assert await limited.check(1, GUILD, OTHER_CHANNEL) is None
    assert await limited.check(2, GUILD, OTHER_CHANNEL) is None
    assert await limited.check(2, GUILD, OTHER_CHANNEL) is not None  # 別人照預設
    # 個別使用者不限制時，頻道上限照樣有效
    await limited.set("channel", CHANNEL, RATE_KEYS["channel"], 1, actor_id=DEV, reason=None)
    assert await limited.check(1, GUILD, CHANNEL) is None
    refusal = await limited.check(1, GUILD, CHANNEL)
    assert refusal is not None and refusal.startswith("這個頻道")


# ── 每日工具使用次數 ──

WEIGHTS = {"a": 1, "heavy": 3}


async def use_tools(quota: TrialQuota, user: int, guild: int | None, *names: str) -> None:
    for name in names:
        await quota.record_tool(user, guild, "s", name)


async def test_tool_uses_are_weighted(make: MakeQuota) -> None:
    quota = make(daily_tool_uses={"user": 5, "guild": 100})
    await use_tools(quota, 1, GUILD, "a", "heavy")  # 1 + 3 = 4
    assert await quota.allow_tools(1, GUILD, WEIGHTS, ["a"]) == [None]
    refused = await quota.allow_tools(1, GUILD, WEIGHTS, ["heavy"])
    assert refused[0] is not None and refused[0].startswith("你今天的工具使用次數已達上限")
    # 同一步的呼叫依序扣：第一個用掉剩下的 1 次，第二個就不行
    first, second = await quota.allow_tools(1, GUILD, WEIGHTS, ["a", "a"])
    assert first is None and second is not None
    assert await quota.allow_tools(2, GUILD, WEIGHTS, ["heavy"]) == [None]  # 別人不受影響


async def test_guild_tool_uses(make: MakeQuota) -> None:
    quota = make(daily_tool_uses={"user": 100, "guild": 3})
    await use_tools(quota, 2, GUILD, "a", "a", "a")
    await use_tools(quota, 2, None, "heavy")  # 私訊不算進伺服器
    refused = await quota.allow_tools(1, GUILD, WEIGHTS, ["a"])
    assert refused[0] is not None and refused[0].startswith("這個伺服器")
    assert await quota.allow_tools(1, OTHER_GUILD, WEIGHTS, ["a"]) == [None]
    assert await quota.allow_tools(1, None, WEIGHTS, ["a"]) == [None]


async def test_tool_uses_overrides(make: MakeQuota) -> None:
    quota = make(daily_tool_uses={"user": 1, "guild": 100})
    await use_tools(quota, 1, GUILD, "a")
    await use_tools(quota, 2, GUILD, "a")
    await quota.set("user", 1, TOOL_KEYS["user"], 2, actor_id=DEV, reason="測試人員")
    assert await quota.allow_tools(1, GUILD, WEIGHTS, ["a"]) == [None]
    assert await quota.allow_tools(2, GUILD, WEIGHTS, ["a"]) != [None]  # 別人照預設
    await quota.set("global", 0, TOOL_KEYS["user"], 10, actor_id=DEV, reason=None)
    assert await quota.allow_tools(2, GUILD, WEIGHTS, ["a"]) == [None]
    await quota.set("guild", GUILD, TOOL_KEYS["guild"], 2, actor_id=DEV, reason=None)
    assert await quota.allow_tools(2, GUILD, WEIGHTS, ["a"]) != [None]


async def test_tool_limit_zero_means_unlimited(make: MakeQuota) -> None:
    # 預設就是 0：使用者與伺服器都不限制
    off = make(daily_tool_uses={"user": 0, "guild": 0})
    await use_tools(off, 3, OTHER_GUILD, *["heavy"] * 50)
    assert await off.allow_tools(3, OTHER_GUILD, WEIGHTS, ["heavy", "heavy"]) == [None, None]
    # 個別對象的覆寫設成 0：只有那位使用者不限制，伺服器上限照樣有效
    quota = make(daily_tool_uses={"user": 1, "guild": 100})
    await use_tools(quota, 1, GUILD, "a")
    await use_tools(quota, 2, GUILD, "a")
    await quota.set("user", 1, TOOL_KEYS["user"], 0, actor_id=DEV, reason="測試人員")
    assert await quota.allow_tools(1, GUILD, WEIGHTS, ["heavy"]) == [None]
    assert await quota.allow_tools(2, GUILD, WEIGHTS, ["a"]) != [None]
    await quota.set("guild", GUILD, TOOL_KEYS["guild"], 2, actor_id=DEV, reason=None)
    refused = await quota.allow_tools(1, GUILD, WEIGHTS, ["a"])
    assert refused[0] is not None and refused[0].startswith("這個伺服器")
    # 全域覆寫設成 0：所有人都不限制
    await quota.set("global", 0, TOOL_KEYS["user"], 0, actor_id=DEV, reason=None)
    assert await quota.allow_tools(2, None, WEIGHTS, ["heavy"]) == [None]


async def test_tool_uses_reset_at_taipei_midnight(make: MakeQuota) -> None:
    # 台灣時間 12-05 23:30 用掉的，不算在 12-06
    yesterday = make(now=datetime(2026, 12, 5, 15, 30, tzinfo=UTC))
    await use_tools(yesterday, 1, GUILD, "heavy", "heavy")
    quota = make(daily_tool_uses={"user": 3, "guild": 100})
    assert await quota.allow_tools(1, GUILD, WEIGHTS, ["heavy"]) == [None]


async def test_tool_uses_do_not_count_as_cost_or_turns(
    usage_repo: UsageRepo, make: MakeQuota
) -> None:
    # 工具紀錄的 token 與費用都是 0：不影響預算，也不多算回合
    quota = make(daily_budget_usd=0.5)
    await usage_repo.add(event(1, "s", 0.4, guild=GUILD))
    await use_tools(quota, 1, GUILD, *["heavy"] * 20)
    assert await usage_repo.cost_since(NOW - timedelta(days=1)) == pytest.approx(0.4)
    assert await usage_repo.cost_since(NOW - timedelta(days=1), guild_id=GUILD) == (
        pytest.approx(0.4)
    )
    assert await quota.turns_today(1) == (1, 2)
    assert await quota.check(1, GUILD, CHANNEL) is None


# ── 寫入與稽核 ──


async def test_every_change_is_audited(
    make: MakeQuota, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    quota = make()
    await quota.set("guild", GUILD, DAILY_BUDGET, 2.0, actor_id=DEV, reason="上限")
    await quota.set("guild", GUILD, DAILY_BUDGET, 2.0, actor_id=DEV, reason="重複")  # 不寫
    await quota.set("guild", GUILD, DAILY_BUDGET, 3.0, actor_id=DEV, reason="調高")
    await quota.set("guild", GUILD, DAILY_BUDGET, None, actor_id=DEV, reason="取消")
    await quota.set("guild", GUILD, DAILY_BUDGET, None, actor_id=DEV, reason="重複")  # 不寫

    rows = await AuditRepo(db_sessions).recent(20)
    got = [(r.actor_id, r.action, r.target, r.old, r.new, r.reason) for r in reversed(rows)]
    target = f"guild:{GUILD}:{DAILY_BUDGET}"
    assert got == [
        (DEV, "quota.set", target, None, 2.0, "上限"),
        (DEV, "quota.set", target, 2.0, 3.0, "調高"),
        (DEV, "quota.set", target, 3.0, None, "取消"),
    ]


async def test_change_rolls_back_when_audit_fails(
    usage_repo: UsageRepo, make: MakeQuota, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 02 §2：稽核寫不進去時，變更也不能生效
    def broken_audit(session: AsyncSession, change: Change, old: Any, new: Any, at: Any) -> None:
        session.add(AuditLog(actor_id=None, action=change.action, target=change.target, at=at))

    quota = make()
    monkeypatch.setattr(quotas_storage, "add_audit", broken_audit)
    with pytest.raises(IntegrityError):
        await quota.set("global", 0, DAILY_TURNS, 0, actor_id=DEV, reason=None)
    assert await quota.check(1, GUILD, CHANNEL) is None


async def test_overrides_lists_every_scope(make: MakeQuota, quota_repo: QuotaRepo) -> None:
    # `/admin` 功能與配額頁列出所有覆寫；刪除後就不在了
    quota = make()
    assert await quota_repo.overrides() == {}
    await quota.set("global", 0, DAILY_TURNS, 9, actor_id=DEV, reason=None)
    await quota.set("user", 1, DAILY_TURNS, 0, actor_id=DEV, reason=None)
    await quota.set("guild", GUILD, DAILY_BUDGET, 2.5, actor_id=DEV, reason=None)
    assert await quota_repo.overrides() == {
        ("global", 0, DAILY_TURNS): 9,
        ("user", 1, DAILY_TURNS): 0,
        ("guild", GUILD, DAILY_BUDGET): 2.5,
    }
    await quota.set("user", 1, DAILY_TURNS, None, actor_id=DEV, reason=None)
    assert ("user", 1, DAILY_TURNS) not in await quota_repo.overrides()
