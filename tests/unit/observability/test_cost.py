from datetime import UTC, datetime, timedelta, timezone

import pytest

from shield_ai.observability.cost import Price, UsageRecorder, cost_usd, is_deepseek_peak
from shield_ai.providers.base import Usage
from shield_ai.storage.usage import UsageRepo

FLASH = Price(input=0.3, cache_hit=0.006, output=1.2)
MONDAY = datetime(2026, 12, 7, tzinfo=UTC)  # 2026-12-07 是星期一


@pytest.mark.parametrize(
    ("at", "peak"),
    [
        (MONDAY.replace(hour=0, minute=59), False),
        (MONDAY.replace(hour=1), True),
        (MONDAY.replace(hour=3, minute=59), True),
        (MONDAY.replace(hour=4), False),
        (MONDAY.replace(hour=6), True),
        (MONDAY.replace(hour=9, minute=59), True),
        (MONDAY.replace(hour=10), False),
        (MONDAY.replace(hour=2) + timedelta(days=5), False),  # 星期六
        # 台灣時間星期一 10:00 = UTC 02:00 → 尖峰
        (datetime(2026, 12, 7, 10, tzinfo=timezone(timedelta(hours=8))), True),
    ],
)
def test_deepseek_peak_hours(at: datetime, peak: bool) -> None:
    assert is_deepseek_peak(at) is peak


def test_cost_counts_cache_hits_separately() -> None:
    usage = Usage(input_tokens=1_000_000, output_tokens=1_000_000, cached_tokens=400_000)
    # 60 萬 miss × 0.3 + 40 萬 hit × 0.006 + 100 萬 output × 1.2
    assert cost_usd(usage, FLASH, peak=True) == pytest.approx(0.18 + 0.0024 + 1.2)
    assert cost_usd(usage, FLASH, peak=False) == pytest.approx((0.18 + 0.0024 + 1.2) / 2)


async def test_recorder_writes_event(usage_repo: UsageRepo) -> None:
    recorder = UsageRecorder(usage_repo, price=FLASH, clock=lambda: MONDAY.replace(hour=2))
    await recorder.record(
        user_id=1, guild_id=None, session_id="s", model="deepseek-flash", usage=Usage(1000, 500)
    )
    assert await usage_repo.turns_since(1, MONDAY) == 1
    assert await usage_repo.cost_since(MONDAY) == pytest.approx((1000 * 0.3 + 500 * 1.2) / 1e6)


async def test_background_memory_work_is_not_a_turn(usage_repo: UsageRepo) -> None:
    recorder = UsageRecorder(usage_repo, price=FLASH, clock=lambda: MONDAY)
    for session_id, purpose in (("s", "chat"), ("s", "memory"), ("summary:7", "memory")):
        await recorder.record(
            user_id=1,
            guild_id=None,
            session_id=session_id,
            model="m",
            usage=Usage(1000, 0),
            purpose=purpose,
        )
    assert await usage_repo.turns_since(1, MONDAY) == 1
    # 費用照算
    assert await usage_repo.cost_since(MONDAY) == pytest.approx(3 * 1000 * 0.3 / 1e6)


@pytest.mark.parametrize(("deepseek", "expected"), [(False, 1.0), (True, 0.5)])
async def test_offpeak_discount_only_with_deepseek_schedule(
    usage_repo: UsageRepo, deepseek: bool, expected: float
) -> None:
    saturday = MONDAY + timedelta(days=5)
    kwargs = {"is_peak": is_deepseek_peak} if deepseek else {}
    recorder = UsageRecorder(usage_repo, price=Price(1, 1, 1), clock=lambda: saturday, **kwargs)
    await recorder.record(
        user_id=1, guild_id=None, session_id="s", model="m", usage=Usage(1_000_000, 0)
    )
    assert await usage_repo.cost_since(MONDAY) == pytest.approx(expected)


class BrokenRepo(UsageRepo):
    def __init__(self) -> None:
        pass

    async def add(self, record: object) -> None:  # type: ignore[override]
        raise OSError("disk full")


async def test_recorder_failure_does_not_raise() -> None:
    recorder = UsageRecorder(BrokenRepo(), price=FLASH)
    await recorder.record(user_id=1, guild_id=None, session_id="s", model="m", usage=Usage(1, 1))
