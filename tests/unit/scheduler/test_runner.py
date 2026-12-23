"""背景迴圈（#586）：準時、不重複、錯過與失敗的處理。"""

from datetime import UTC, date, datetime, time, timedelta

import pytest
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.access import Decision
from shield_ai.scheduler import REMIND, Delivery, Rule, Scheduler, zone
from shield_ai.scheduler.runner import FAILED, INTERRUPTED, REFUSED
from shield_ai.storage.models import ScheduledTaskRow
from shield_ai.storage.scheduled_tasks import ScheduledTaskRepo

Sessions = async_sessionmaker[AsyncSession]
START = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
"""台灣時間 09:00。"""
DAILY = Rule(time=time(10))
ONCE = Rule(date=date(2026, 12, 24), time=time(10))
AT = datetime(2026, 12, 24, 2, 0, tzinfo=UTC)
"""台灣時間 10:00：DAILY 與 ONCE 的第一次。"""


class World:
    def __init__(self, sessions: Sessions) -> None:
        self.sessions = sessions
        self.repo = ScheduledTaskRepo(sessions)
        self.now = START
        self.enabled = True
        self.blocked: set[int] = set()
        self.results: list[Delivery | Exception] = []
        """接下來每次傳送的結果；用完就是成功。"""
        self.sent: list[tuple[int, str, datetime | None]] = []
        # 假的存取控制就是自己（`check`）
        self.scheduler = Scheduler(
            self.repo, self, FakeFlags(self), self.remind, clock=lambda: self.now
        )

    async def check(self, user_id: int, guild_id: int | None, channel_id: int) -> Decision:
        assert guild_id is None
        return Decision(False, "擋下") if user_id in self.blocked else Decision(True)

    async def remind(self, user_id: int, text: str, planned: datetime | None) -> Delivery:
        self.sent.append((user_id, text, planned))
        result = self.results.pop(0) if self.results else Delivery.SENT
        if isinstance(result, Exception):
            raise result
        return result

    async def add(self, rule: Rule, user_id: int = 1, text: str = "繳費") -> int:
        at = rule.next_after(self.now, zone("Asia/Taipei"))
        assert at is not None
        return await self.repo.add(
            user_id, REMIND, text, rule.model_dump(mode="json"), "Asia/Taipei", at, self.now
        )

    async def rows(self) -> list[ScheduledTaskRow]:
        async with self.sessions() as session:
            return list(await session.scalars(select(ScheduledTaskRow)))

    async def tick(self, now: datetime) -> None:
        self.now = now
        await self.scheduler.tick()


class FakeFlags:
    def __init__(self, world: World) -> None:
        self._world = world

    async def enabled(
        self, key: str, *, guild_id: int | None, channel_id: int | None, user_id: int | None
    ) -> bool:
        assert key == "proactive"
        return self._world.enabled


@pytest.fixture
def world(db_sessions: Sessions) -> World:
    return World(db_sessions)


async def test_once_is_sent_on_time_and_removed(world: World) -> None:
    await world.add(ONCE)
    await world.tick(AT - timedelta(seconds=1))
    assert world.sent == []
    await world.tick(AT)
    await world.tick(AT + timedelta(seconds=20))
    assert world.sent == [(1, "繳費", None)]
    assert await world.rows() == []


async def test_daily_runs_once_a_day(world: World) -> None:
    await world.add(DAILY)
    for minute in range(3):
        await world.tick(AT + timedelta(minutes=minute))
    assert len(world.sent) == 1
    [row] = await world.rows()
    assert row.next_run_at == AT + timedelta(days=1) and row.last_run_at == AT
    await world.tick(AT + timedelta(days=1))
    assert len(world.sent) == 2


async def test_crash_while_sending_does_not_repeat(world: World) -> None:
    await world.add(DAILY)
    once = await world.add(ONCE, user_id=2)
    world.results = [RuntimeError("當機"), RuntimeError("當機")]
    await world.tick(AT)
    assert len(world.sent) == 2  # 一個出錯，另一個照樣執行
    await world.tick(AT + timedelta(minutes=1))
    assert len(world.sent) == 2
    # 重新啟動：不知道一次性的有沒有送出，改成暫停讓本人看到
    assert await world.repo.pause_interrupted(INTERRUPTED) == 1
    [paused] = [r for r in await world.rows() if r.status == "paused"]
    assert (paused.id, paused.pause_reason) == (once, INTERRUPTED)


async def test_missed_while_offline(world: World) -> None:
    await world.add(DAILY, text="每天")
    await world.add(ONCE, text="一次")
    await world.tick(AT + timedelta(hours=3))
    assert world.sent == [(1, "一次", AT)]  # 重複的晚太久就跳過；一次性的補送並註明時間
    [row] = await world.rows()
    assert row.next_run_at == AT + timedelta(days=1)


async def test_slightly_late_repeat_is_still_sent(world: World) -> None:
    await world.add(DAILY)
    await world.tick(AT + timedelta(minutes=30))
    assert world.sent == [(1, "繳費", AT)]


async def test_waits_while_disabled_or_blocked(world: World) -> None:
    await world.add(ONCE)
    world.enabled = False
    await world.tick(AT)
    world.enabled = True
    world.blocked = {1}
    await world.tick(AT + timedelta(minutes=1))
    assert world.sent == []
    world.blocked = set()
    await world.tick(AT + timedelta(minutes=2))
    assert world.sent == [(1, "繳費", None)]


async def test_refused_dm_pauses(world: World) -> None:
    await world.add(DAILY)
    world.results = [Delivery.REFUSED]
    await world.tick(AT)
    await world.tick(AT + timedelta(days=1))
    assert len(world.sent) == 1
    [row] = await world.rows()
    assert (row.status, row.pause_reason) == ("paused", REFUSED)


async def test_retries_then_pauses(world: World) -> None:
    await world.add(ONCE)
    world.results = [Delivery.FAILED] * 3
    for n in range(4):
        await world.tick(AT + timedelta(minutes=5 * n))
    assert len(world.sent) == 3
    [row] = await world.rows()
    assert (row.status, row.pause_reason) == ("paused", FAILED)


async def test_success_resets_failures(world: World) -> None:
    await world.add(DAILY)
    world.results = [Delivery.FAILED, Delivery.FAILED]
    for n in range(3):
        await world.tick(AT + timedelta(minutes=5 * n))
    [row] = await world.rows()
    assert (row.status, row.failures) == ("active", 0)
    assert row.next_run_at == AT + timedelta(days=1)


async def test_deleted_after_reading_is_not_run(world: World) -> None:
    await world.add(ONCE)
    [task] = await world.repo.due(AT)
    async with world.sessions.begin() as session:
        await session.delete(await session.get_one(ScheduledTaskRow, task.id))
    assert not await world.repo.claim(task, None)


async def test_log_has_no_content(world: World) -> None:
    await world.add(ONCE, text="私人的事")
    world.results = [RuntimeError("私人的事")]
    with structlog.testing.capture_logs() as logs:
        await world.tick(AT)
    assert logs and "私人的事" not in str(logs)
