from datetime import UTC, datetime, timedelta

from shield_ai.control.quotas import TrialQuota
from shield_ai.storage.usage import UsageRecord, UsageRepo

# 台灣時間 2026-12-06 10:00
NOW = datetime(2026, 12, 6, 2, tzinfo=UTC)


def event(user: int, session: str, cost: float, at: datetime = NOW) -> UsageRecord:
    return UsageRecord(user, None, session, "m", "chat", 1, 1, 0, 0, cost, at)


def quota(repo: UsageRepo, now: datetime = NOW, **kwargs: float) -> TrialQuota:
    limits = {"daily_turns_per_user": 2, "daily_budget_usd": 1.0, "monthly_budget_usd": 5.0}
    limits.update(kwargs)
    return TrialQuota(repo, clock=lambda: now, **limits)  # type: ignore[arg-type]


async def test_allows_within_limits(usage_repo: UsageRepo) -> None:
    await usage_repo.add(event(1, "a", 0.1))
    assert await quota(usage_repo).check(1) is None


async def test_daily_turns_per_user(usage_repo: UsageRepo) -> None:
    for session in ["a", "a", "b"]:  # 同一回合的多次呼叫只算一次
        await usage_repo.add(event(1, session, 0.01))
    refusal = await quota(usage_repo).check(1)
    assert refusal is not None and "每日上限 2 次" in refusal
    assert await quota(usage_repo).check(2) is None  # 別人不受影響


async def test_day_resets_at_taipei_midnight(usage_repo: UsageRepo) -> None:
    # 台灣時間 12-05 23:30（UTC 15:30）用掉的，不算在 12-06
    yesterday = datetime(2026, 12, 5, 15, 30, tzinfo=UTC)
    for session in ["a", "b"]:
        await usage_repo.add(event(1, session, 0.6, at=yesterday))
    assert await quota(usage_repo).check(1) is None
    # 台灣時間 12-06 00:10（UTC 12-05 16:10）就算今天
    await usage_repo.add(event(1, "c", 0.01, at=yesterday + timedelta(minutes=40)))
    await usage_repo.add(event(1, "d", 0.01, at=yesterday + timedelta(minutes=40)))
    assert await quota(usage_repo).check(1) is not None


async def test_daily_budget(usage_repo: UsageRepo) -> None:
    await usage_repo.add(event(2, "x", 1.0))
    refusal = await quota(usage_repo).check(1)
    assert refusal is not None and "今天的服務額度" in refusal


async def test_monthly_budget(usage_repo: UsageRepo) -> None:
    await usage_repo.add(event(2, "x", 5.0, at=NOW - timedelta(days=3)))
    refusal = await quota(usage_repo).check(1)
    assert refusal is not None and "這個月" in refusal
    # 上個月的不算
    assert await quota(usage_repo, now=NOW + timedelta(days=26)).check(1) is None


async def test_turns_today(usage_repo: UsageRepo) -> None:
    await usage_repo.add(event(1, "old", 0.01, at=datetime(2026, 12, 5, 15, 30, tzinfo=UTC)))
    for session in ["a", "a", "b"]:
        await usage_repo.add(event(1, session, 0.01))
    assert await quota(usage_repo).turns_today(1) == (2, 2)
