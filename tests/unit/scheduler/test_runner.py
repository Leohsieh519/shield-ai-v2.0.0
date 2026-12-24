"""背景迴圈（#586）：準時、不重複、錯過與失敗的處理。"""

from datetime import UTC, date, datetime, time, timedelta

import pytest
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.access import Decision
from shield_ai.control.quotas import DAILY_RUNS
from shield_ai.scheduler import REMIND, RUN, Delivery, Rule, Scheduler, zone
from shield_ai.scheduler.runner import (
    CAPPED,
    ERROR,
    ERRORS,
    FAILED,
    INTERRUPTED,
    REFUSED,
)
from shield_ai.storage.models import ScheduledTaskRow
from shield_ai.storage.scheduled_tasks import ScheduledTaskRepo

MAX_DAILY_RUNS = 3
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
        self.daily_runs = MAX_DAILY_RUNS
        self.blocked: set[int] = set()
        self.results: list[Delivery | Exception] = []
        """接下來每次傳送的結果；用完就是成功。"""
        self.sent: list[tuple[int, str, datetime | None]] = []
        self.runs: list[tuple[int, str, datetime | None]] = []
        self.notices: list[tuple[int, str]] = []
        self.asked: list[tuple[int, int, str, datetime]] = []
        # 假的存取控制就是自己（`check`）
        self.scheduler = Scheduler(
            self.repo,
            self,
            FakeFlags(self),
            {
                REMIND: lambda t, late: self.remind(t.user_id, t.prompt, late),
                RUN: lambda t, late: self.auto_run(t.user_id, t.prompt, late),
            },
            self.notice,
            self.ask,
            self.limit,
            clock=lambda: self.now,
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

    async def auto_run(self, user_id: int, text: str, planned: datetime | None) -> Delivery:
        self.runs.append((user_id, text, planned))
        result = self.results.pop(0) if self.results else Delivery.SENT
        assert isinstance(result, Delivery)
        return result

    async def notice(self, user_id: int, text: str) -> Delivery:
        self.notices.append((user_id, text))
        return Delivery.SENT

    async def limit(self, user_id: int, key: str) -> int:
        assert key == DAILY_RUNS
        return self.daily_runs

    async def ask(self, user_id: int, task_id: int, text: str, by: datetime) -> Delivery:
        self.asked.append((user_id, task_id, text, by))
        result = self.results.pop(0) if self.results else Delivery.SENT
        assert isinstance(result, Delivery)
        return result

    async def add(
        self, rule: Rule, user_id: int = 1, text: str = "繳費", kind: str = REMIND
    ) -> int:
        at = rule.next_after(self.now, zone("Asia/Taipei"))
        assert at is not None
        return await self.repo.add(
            user_id, kind, text, rule.model_dump(mode="json"), "Asia/Taipei", at, self.now
        )

    async def rows(self) -> list[ScheduledTaskRow]:
        async with self.sessions() as session:
            return list(await session.scalars(select(ScheduledTaskRow)))

    async def tick(self, now: datetime, kind: str = REMIND) -> None:
        self.now = now
        await self.scheduler.tick(kind)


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
    # 不知道一次性的有沒有送出：下一輪改成暫停讓本人看到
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
    [task] = await world.repo.due(REMIND, AT)
    async with world.sessions.begin() as session:
        await session.delete(await session.get_one(ScheduledTaskRow, task.id))
    assert not await world.repo.claim(task, None)


async def test_log_has_no_content(world: World) -> None:
    await world.add(ONCE, text="私人的事")
    world.results = [RuntimeError("私人的事")]
    with structlog.testing.capture_logs() as logs:
        await world.tick(AT)
    assert logs and "私人的事" not in str(logs)


async def test_run_uses_its_own_handler_and_loop(world: World) -> None:
    await world.add(DAILY, text="整理新聞", kind=RUN)
    await world.tick(AT)  # 提醒的迴圈不碰排程
    assert world.runs == [] and world.sent == []
    await world.tick(AT, RUN)
    await world.tick(AT + timedelta(seconds=20), RUN)
    assert world.runs == [(1, "整理新聞", None)] and world.sent == []
    [row] = await world.rows()
    assert row.next_run_at == AT + timedelta(days=1) and row.last_run_at == AT


async def test_reminder_loop_does_not_pause_a_running_run(world: World) -> None:
    """一次性的排程正在做（`next_run_at` 是 NULL）時，提醒的迴圈不能當成中斷。"""
    await world.add(ONCE, kind=RUN)
    [task] = await world.repo.due(RUN, AT)
    assert await world.repo.claim(task, None)
    await world.tick(AT)
    assert [r.status for r in await world.rows()] == ["active"]
    await world.tick(AT, RUN)
    assert [(r.status, r.pause_reason) for r in await world.rows()] == [("paused", INTERRUPTED)]


async def test_failed_run_waits_for_next_time_and_pauses_after_three(world: World) -> None:
    await world.add(DAILY, text="整理新聞", kind=RUN)
    for day in range(3):
        world.results = [Delivery.ERROR]
        at = AT + timedelta(days=day)
        await world.tick(at, RUN)
        await world.tick(at + timedelta(minutes=10), RUN)  # 不重試
        assert len(world.runs) == day + 1
    [row] = await world.rows()
    assert (row.status, row.pause_reason) == ("paused", ERRORS)
    [(user_id, text)] = world.notices
    assert user_id == 1 and "已經暫停" in text and "> 整理新聞" in text


async def test_successful_run_resets_failures(world: World) -> None:
    await world.add(DAILY, kind=RUN)
    world.results = [Delivery.ERROR, Delivery.ERROR, Delivery.SENT, Delivery.ERROR]
    for day in range(4):
        await world.tick(AT + timedelta(days=day), RUN)
    [row] = await world.rows()
    assert (row.status, row.failures) == ("active", 1)


async def test_failed_once_run_is_kept_as_paused(world: World) -> None:
    await world.add(ONCE, kind=RUN)
    world.results = [Delivery.ERROR]
    await world.tick(AT, RUN)
    assert [(r.status, r.pause_reason) for r in await world.rows()] == [("paused", ERROR)]


async def test_daily_cap_is_per_user_and_resets_at_local_midnight(world: World) -> None:
    for n in range(MAX_DAILY_RUNS + 1):
        await world.add(DAILY, text=f"第 {n} 個", kind=RUN)
    await world.add(DAILY, user_id=2, text="別人的", kind=RUN)
    await world.tick(AT, RUN)
    assert len([r for r in world.runs if r[0] == 1]) == MAX_DAILY_RUNS
    assert (2, "別人的", None) in world.runs
    [(user_id, text)] = world.notices
    assert user_id == 1 and CAPPED in text and f"> 第 {MAX_DAILY_RUNS} 個" in text
    # 隔天重新計算
    world.runs.clear()
    await world.tick(AT + timedelta(days=1), RUN)
    assert len([r for r in world.runs if r[0] == 1]) == MAX_DAILY_RUNS


async def test_capped_once_run_is_paused(world: World) -> None:
    for _ in range(MAX_DAILY_RUNS):
        await world.add(DAILY, kind=RUN)
    await world.add(ONCE, kind=RUN)
    await world.tick(AT, RUN)
    paused = [r.pause_reason for r in await world.rows() if r.status == "paused"]
    assert paused == [CAPPED]


async def test_zero_daily_limit_means_unlimited(world: World) -> None:
    world.daily_runs = 0
    for n in range(MAX_DAILY_RUNS + 2):
        await world.add(DAILY, text=f"第 {n} 個", kind=RUN)
    await world.tick(AT, RUN)
    assert len(world.runs) == MAX_DAILY_RUNS + 2
