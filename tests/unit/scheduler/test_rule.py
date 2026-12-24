"""任務的下一次時間（#586）。"""

from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from shield_ai.scheduler import Rule, zone

TAIPEI = zone("Asia/Taipei")
NOW = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
"""台灣時間 12/24（星期四）09:00。"""


def test_taipei_needs_no_tzdata() -> None:
    assert isinstance(TAIPEI, timezone) and TAIPEI.utcoffset(None) == timedelta(hours=8)


@pytest.mark.parametrize(
    ("rule", "expected"),
    [
        (Rule(date=date(2026, 12, 25), time=time(15)), datetime(2026, 12, 25, 7, tzinfo=UTC)),
        (Rule(date=date(2026, 12, 24), time=time(8)), None),  # 已經過了
        (Rule(date=date(2026, 12, 24), time=time(9)), None),  # 剛好現在不算下一次
        (Rule(time=time(10)), datetime(2026, 12, 24, 2, tzinfo=UTC)),
        (Rule(time=time(8)), datetime(2026, 12, 25, 0, tzinfo=UTC)),
        (Rule(time=time(8), weekdays=(0, 5)), datetime(2026, 12, 26, 0, tzinfo=UTC)),
        # 每週四 08:00，今天的已經過了：下週四
        (Rule(time=time(8), weekdays=(3,)), datetime(2026, 12, 31, 0, tzinfo=UTC)),
    ],
)
def test_next_after(rule: Rule, expected: datetime | None) -> None:
    assert rule.next_after(NOW, TAIPEI) == expected


def test_uses_the_local_date() -> None:
    # UTC 還是 12/24，台灣已經 12/25 01:00
    late = datetime(2026, 12, 24, 17, 0, tzinfo=UTC)
    assert Rule(time=time(8)).next_after(late, TAIPEI) == datetime(2026, 12, 25, 0, tzinfo=UTC)


def test_keeps_local_time_across_dst() -> None:
    new_york = ZoneInfo("America/New_York")  # 2027-03-14 開始夏令時間
    before = datetime(2027, 3, 13, 14, 0, tzinfo=UTC)
    first = Rule(time=time(8)).next_after(before, new_york)
    assert first == datetime(2027, 3, 14, 12, 0, tzinfo=UTC)  # 前一天的 08:00 是 13:00 UTC


@pytest.mark.parametrize(
    "bad",
    [
        {"date": "2026-12-25", "time": "08:00", "weekdays": [1]},
        {"time": "08:00", "weekdays": [7]},
        {"time": "25:00"},
    ],
)
def test_rejects_bad_rules(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Rule.model_validate(bad)


def test_round_trips_through_json() -> None:
    rule = Rule(time=time(8), weekdays=(0, 2))
    assert Rule.model_validate(rule.model_dump(mode="json")) == rule


def test_every_counts_from_now_and_has_a_minimum() -> None:
    assert Rule(every=90).next_after(NOW, TAIPEI) == NOW + timedelta(minutes=90)
    for bad in ({"every": 29}, {"every": 30, "time": time(8)}, {"every": 30, "weekdays": (1,)}, {}):
        with pytest.raises(ValidationError):
            Rule.model_validate(bad)
