"""有時效的記憶（10 §4.4、#734）：到期日由程式檢查，過了最後一天就不再使用。"""

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.agent.inbound import Scope
from shield_ai.memory.expiry import MAX_DAYS, dated, expires_at, last_day
from shield_ai.memory.extract import AutoLearner
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.retrieval import MemoryRetriever
from shield_ai.memory.store import ANYWHERE, SUPERSEDED_DAYS, MemoryStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.providers.base import Message

DM = Scope(channel_id=5, bot_dm=True)
SEEN = (ANYWHERE,)
WEDNESDAY = datetime(2027, 1, 6, 17, tzinfo=UTC)
"""台灣時間已經是 1/7（星期四）凌晨 1 點。"""


class Clock:
    def __init__(self) -> None:
        self.now = WEDNESDAY

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(migrated_sessions: async_sessionmaker[AsyncSession], clock: Clock) -> MemoryStore:
    return MemoryStore(migrated_sessions, clock=clock)


def learner(store: MemoryStore, clock: Clock, *memories: dict[str, Any]) -> AutoLearner:
    base = {"category": "basic", "sensitive": False, "about_user": True, "kind": "temporary"}

    async def complete(user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        assert "<today>2027-01-07（星期四）</today>" in messages[-1].content
        return json.dumps({"memories": [base | m for m in memories]})

    return AutoLearner(store, complete, incognito=Incognito(), writes=TurnWrites(), clock=clock)


async def contents(store: MemoryStore) -> list[str]:
    return [m.content for m in await store.recent(1, visibilities=SEEN, limit=9)]


def test_last_day_is_checked_in_taiwan_time() -> None:
    today = date(2027, 1, 7)
    assert expires_at(today, WEDNESDAY) is None
    assert expires_at(today + timedelta(days=MAX_DAYS + 1), WEDNESDAY) is None
    assert expires_at(today + timedelta(days=MAX_DAYS), WEDNESDAY) is not None
    end = expires_at(date(2027, 1, 10), WEDNESDAY)
    assert end == datetime(2027, 1, 10, 16, tzinfo=UTC)  # 台灣時間 1/11 零點
    assert last_day(end) == date(2027, 1, 10)


async def test_trip_is_used_until_the_last_day(store: MemoryStore, clock: Clock) -> None:
    home = await store.add(1, "住在高雄", category="basic", visibility=ANYWHERE)
    auto = learner(store, clock, {"content": "在臺北出差", "until": "2027-01-10", "replaces": home})
    assert len(await auto.learn("s", 1, DM, "我這週在臺北出差", "好")) == 1
    # 平常住的地方不會被換掉，兩條都帶入，暫時的寫明到哪一天
    found = await MemoryRetriever(store).relevant(1, DM, "明天天氣？")
    assert {m.content for m in found} == {"住在高雄", "在臺北出差"}
    [trip] = [m for m in found if m.expires_at is not None]
    assert dated(trip) == "（2027-01-07，只到 2027-01-10 為止）"

    clock.now = datetime(2027, 1, 10, 15, 59, tzinfo=UTC)
    assert len(await contents(store)) == 2
    clock.now = datetime(2027, 1, 10, 16, tzinfo=UTC)
    assert await contents(store) == ["住在高雄"]  # 還沒清理就已經不用了
    assert await store.get(1, trip.id, visibilities=SEEN) is None
    assert (await store.page(1, visibilities=SEEN, offset=0, limit=9))[1] == 1


@pytest.mark.parametrize("until", [None, "", "這週日", "2027-01-07", "2026-12-31", "2028-01-01"])
async def test_without_a_usable_date_it_is_not_kept(
    store: MemoryStore, clock: Clock, until: str | None
) -> None:
    # 一條的日期寫錯，不影響同一輪的其他記憶
    auto = learner(
        store, clock, {"content": "在臺北", "until": until}, {"content": "叫阿昊", "kind": "direct"}
    )
    await auto.learn("s", 1, DM, "我在臺北", "好")
    assert await contents(store) == ["叫阿昊"]
    assert dict(auto.counts) == {"one_off": 1, "saved": 1}


@pytest.mark.parametrize("filled", [True, False])
async def test_changed_plan_replaces_the_temporary_one(
    store: MemoryStore, clock: Clock, filled: bool
) -> None:
    """內容一樣、到期日不同：換成新的日期，不會當成重複，模型沒填 `replaces` 也一樣。"""
    old = await store.add(
        1,
        "在臺北出差",
        category="basic",
        visibility=ANYWHERE,
        expires_at=expires_at(date(2027, 1, 10), clock.now),
    )
    replaces = old if filled else None
    auto = learner(
        store, clock, {"content": "在臺北出差", "until": "2027-01-17", "replaces": replaces}
    )
    auto_saved = await auto.learn("s", 1, DM, "出差延到下週日", "好")
    [kept] = await store.recent(1, visibilities=SEEN, limit=9)
    assert [kept.id] == auto_saved and kept.expires_at is not None
    assert last_day(kept.expires_at) == date(2027, 1, 17)


async def test_moving_there_for_good_makes_it_long_term(store: MemoryStore, clock: Clock) -> None:
    end = expires_at(date(2027, 1, 10), clock.now)
    await store.add(1, "在臺北", category="basic", visibility=ANYWHERE, expires_at=end)
    await learner(store, clock, {"content": "在臺北", "kind": "direct"}).learn(
        "s", 1, DM, "我決定搬來臺北了", "好"
    )
    [kept] = await store.recent(1, visibilities=SEEN, limit=9)
    assert kept.expires_at is None


async def test_temporary_basics_do_not_push_out_long_term_ones(
    store: MemoryStore, clock: Clock
) -> None:
    for content in ("叫阿昊", "住在高雄", "是工程師"):
        await store.add(1, content, category="basic", visibility=ANYWHERE)
    end = expires_at(date(2027, 1, 10), clock.now)
    await store.add(1, "在臺北", category="basic", visibility=ANYWHERE, expires_at=end)
    found = await MemoryRetriever(store).relevant(1, DM, "明天天氣？")
    assert {m.content for m in found} == {"叫阿昊", "住在高雄", "是工程師", "在臺北"}


async def test_purge_deletes_expired_and_old_replaced(
    store: MemoryStore, clock: Clock, tmp_path: Path
) -> None:
    end = expires_at(date(2027, 1, 10), clock.now)
    trip = await store.add(1, "在臺北", category="basic", visibility=ANYWHERE, expires_at=end)
    first = await store.add(1, "住在臺中", category="basic", visibility=ANYWHERE)
    second = await store.add(1, "住在高雄", category="basic", visibility=ANYWHERE, supersedes=first)
    assert await store.purge() == 0

    clock.now = WEDNESDAY + timedelta(days=5)
    assert await store.purge() == 1  # 過期的；剛被取代的還留著供復原
    clock.now = WEDNESDAY + timedelta(days=SUPERSEDED_DAYS)
    assert await store.purge() == 1
    assert await contents(store) == ["住在高雄"]
    with sqlite3.connect(tmp_path / "migrated.db") as conn:
        assert conn.execute("SELECT id, supersedes_id FROM memories").fetchall() == [(second, None)]
        deleted = conn.execute(
            "SELECT memory_id, actor FROM memory_events WHERE action = 'delete' ORDER BY id"
        ).fetchall()
    assert deleted == [(trip, "system"), (first, "system")]
