"""有時效的記憶（10 §4.4、#734）：日期由程式檢查，過了最後一天就不再使用。

一律照台灣時間算，和告訴模型的「今天」相同（`agent/prompts.today_block`）。
"""

from datetime import UTC, date, datetime, time, timedelta, timezone

from shield_ai.memory.store import StoredMemory

TAIPEI = timezone(timedelta(hours=8))
MAX_DAYS = 90
"""最後一天最多在多久以後；更久的當成長期的事。"""


def expires_at(until: date, now: datetime) -> datetime | None:
    """`until`（最後一天）結束的時間；不在今天之後、或超過 `MAX_DAYS` 天時是 None。"""
    today = now.astimezone(TAIPEI).date()
    if not today < until <= today + timedelta(days=MAX_DAYS):
        return None
    return datetime.combine(until + timedelta(days=1), time(), TAIPEI).astimezone(UTC)


def last_day(expires: datetime) -> date:
    return (expires.astimezone(TAIPEI) - timedelta(seconds=1)).date()


def dated(memory: StoredMemory) -> str:
    """給模型看的日期：記住的日期，有時效的再加上最後一天。"""
    remembered = f"{memory.created_at.astimezone(TAIPEI):%Y-%m-%d}"
    if memory.expires_at is None:
        return f"（{remembered}）"
    return f"（{remembered}，只到 {last_day(memory.expires_at):%Y-%m-%d} 為止）"
