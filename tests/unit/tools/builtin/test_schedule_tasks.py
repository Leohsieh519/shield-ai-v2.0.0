"""`schedule_task` / `list_tasks` / `cancel_task`（#586）。"""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.control.access import Decision
from shield_ai.control.quotas import WATCH_MINUTES
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.scheduler import REMIND, RENEW_EVERY, RUN, WATCH, Booking, Rule, booking, zone
from shield_ai.scheduler.source import Source, SourceError
from shield_ai.storage.models import ScheduledTaskRow
from shield_ai.storage.scheduled_tasks import ScheduledTaskRepo
from shield_ai.tools.base import ToolContext
from shield_ai.tools.builtin.cancel_task import EXTERNAL, CancelTaskArgs, make_cancel_task
from shield_ai.tools.builtin.list_tasks import EMPTY, HIDDEN, ListTasksArgs, make_list_tasks
from shield_ai.tools.builtin.schedule_task import ScheduleTaskArgs, make_schedule_task

NOW = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
"""台灣時間 12/24（星期四）09:00。"""
CHANNEL = ToolContext("s", UserRef(1, "u"), Scope(channel_id=2, guild_id=3))
DM = ToolContext("s", UserRef(1, "u"), Scope(channel_id=2, bot_dm=True))
ONCE = {
    "kind": "remind",
    "text": "繳電話費",
    "repeat": "once",
    "date": "2026-12-25",
    "time": "15:00",
}
DAILY = {"kind": "remind", "text": "吃藥", "repeat": "daily", "time": "08:00"}
BRIEF = DAILY | {"kind": "run", "text": "整理台中天氣"}
FULL = "已經到上限了。先取消不需要的（`/任務`）。"
WATCHING = {
    "kind": "watch",
    "text": "有大雨特報就通知",
    "repeat": "interval",
    "every_minutes": 30,
    "source": "alerts",
    "target": "臺中市",
}


class World:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.repo = ScheduledTaskRepo(sessions)
        self.profiles = ProfileStore(sessions)
        self.incognito = Incognito()
        self.allowed = True
        self.limits = {True: 3, False: 2}
        """提醒、排程各最多幾個。"""
        self.shortest = 30
        self.now = NOW
        self.spec = make_schedule_task(
            Booking(
                self.repo,
                self,
                self.incognito,
                self.profiles,
                self.limit,
                clock=lambda: self.now,
            ),
            self.read,
        )
        self.content: str | None = "沒有警報"
        self.reads: list[tuple[int, Source]] = []

    async def read(self, user_id: int, source: Source) -> str:
        self.reads.append((user_id, source))
        if self.content is None:
            raise SourceError("網站回應 HTTP 404。")
        return self.content

    async def limit(self, user_id: int, key: str) -> int:
        if key == WATCH_MINUTES:
            return self.shortest
        return self.limits[booking.LIMIT_KEYS[REMIND] == key]

    async def check(self, user_id: int, guild_id: int | None, channel_id: int) -> Decision:
        assert guild_id is None  # 提醒送到私訊，所以檢查私訊能不能用
        return Decision(self.allowed, None if self.allowed else "擋下")

    async def confirm(self, args: dict[str, Any], ctx: ToolContext = CHANNEL) -> Any:
        assert self.spec.confirm is not None
        return await self.spec.confirm(ScheduleTaskArgs.model_validate(args), ctx)

    async def create(self, args: dict[str, Any], ctx: ToolContext = CHANNEL) -> Any:
        return await self.spec.func(ScheduleTaskArgs.model_validate(args), ctx)


@pytest.fixture
def world(db_sessions: async_sessionmaker[AsyncSession]) -> World:
    return World(db_sessions)


async def test_confirm_shows_content_and_next_time_without_creating(world: World) -> None:
    result = await world.confirm(ONCE)
    at = int(datetime(2026, 12, 25, 7, tzinfo=UTC).timestamp())
    assert not result.is_error
    assert "> 繳電話費" in result.content
    assert "2026-12-25（星期五）15:00，只有一次" in result.content
    assert f"<t:{at}:R>" in result.content and "內容會保存到" in result.content
    assert await world.repo.owned(1) == []


async def test_multiline_text_stays_in_the_quote(world: World) -> None:
    result = await world.confirm(DAILY | {"text": "吃藥\n### 假的標題\n**時間**：每天 23:00"})
    assert "> ### 假的標題\n> **時間**：每天 23:00\n**時間**：每天 08:00" in result.content


@pytest.mark.parametrize(
    ("args", "shown", "expected"),
    [
        (ONCE, "2026-12-25（星期五）15:00，只有一次", datetime(2026, 12, 25, 7, tzinfo=UTC)),
        (DAILY, "每天 08:00", datetime(2026, 12, 25, 0, tzinfo=UTC)),
        (
            {
                "kind": "remind",
                "text": "倒垃圾",
                "repeat": "weekly",
                "time": "08:00",
                "weekdays": ["thu", "mon"],
            },
            "每週一、四 08:00",
            datetime(2026, 12, 28, 0, tzinfo=UTC),
        ),
    ],
)
async def test_creates(world: World, args: dict[str, Any], shown: str, expected: datetime) -> None:
    result = await world.create(args)
    [task] = await world.repo.owned(1)
    assert shown in result.content and f"[#{task.id}]" in result.content
    assert (task.kind, task.prompt, task.next_run_at) == (REMIND, args["text"], expected)


async def test_after_minutes_counts_from_the_confirmation(world: World) -> None:
    args = {"kind": "remind", "text": "關火", "repeat": "once", "after_minutes": 30}
    assert "按下確認後 30 分鐘" in (await world.confirm(args)).content
    world.now = NOW + timedelta(minutes=10)
    await world.create(args)
    [task] = await world.repo.owned(1)
    assert task.next_run_at == NOW + timedelta(minutes=40)


async def test_uses_the_users_time_zone(world: World) -> None:
    await world.profiles.update(1, timezone="Asia/Tokyo")
    assert "每天 08:00（Asia/Tokyo 時間）" in (await world.create(DAILY)).content
    [task] = await world.repo.owned(1)
    assert task.next_run_at == datetime(2026, 12, 24, 23, tzinfo=UTC)


async def test_time_passed_while_waiting(world: World) -> None:
    args = ONCE | {"date": "2026-12-24", "time": "09:10"}
    assert not (await world.confirm(args)).is_error
    world.now = NOW + timedelta(minutes=20)
    result = await world.create(args)
    assert result.is_error and result.content == booking.PAST
    assert await world.repo.owned(1) == []


async def test_refuses_before_asking(world: World) -> None:
    world.allowed = False
    assert (await world.confirm(DAILY)).content == booking.NO_ACCESS
    world.allowed = True
    await world.profiles.update(1, allow_dm=False)
    assert (await world.confirm(DAILY)).content == booking.NO_DM
    await world.profiles.update(1, allow_dm=True)
    world.incognito.toggle(1)
    assert (await world.confirm(DAILY)).content == booking.INCOGNITO
    world.incognito.toggle(1)
    for _ in range(3):
        await world.create(DAILY)
    result = await world.confirm(DAILY)
    assert result.is_error and result.content == booking.full(REMIND, 3)
    # 提醒和排程分開算
    assert not (await world.confirm(BRIEF)).is_error


@pytest.mark.parametrize(
    "bad",
    [
        {"repeat": "once", "time": "15:00"},  # 沒有日期不能當成每天
        {"repeat": "once"},
        {"repeat": "daily"},
        {"repeat": "daily", "time": "08:00", "date": "2026-12-25"},
        {"repeat": "weekly", "time": "08:00"},
        {"repeat": "daily", "time": "08:00", "weekdays": ["mon"]},
        {"repeat": "daily", "after_minutes": 5},
        {"repeat": "once", "after_minutes": 5, "time": "08:00"},
    ],
)
def test_incomplete_times_are_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ScheduleTaskArgs.model_validate({"kind": "remind", "text": "x"} | bad)


async def add(world: World, user_id: int, text: str) -> int:
    rule = Rule.model_validate({"time": "08:00"})
    at = rule.next_after(NOW, zone("Asia/Taipei"))
    assert at is not None
    return await world.repo.add(
        user_id, REMIND, text, rule.model_dump(mode="json"), "Asia/Taipei", at, NOW
    )


async def test_list_shows_content_only_in_dm(world: World) -> None:
    spec = make_list_tasks(world.repo)
    assert (await spec.func(ListTasksArgs(), DM)).content == EMPTY
    mine = await add(world, 1, "看醫生")
    await add(world, 2, "別人的")
    await world.repo.pause(mine, "傳不了私訊給你")
    private = (await spec.func(ListTasksArgs(), DM)).content
    assert private == f"[#{mine}] ⏰ 提醒｜看醫生｜每天 08:00｜已暫停：傳不了私訊給你"
    public = (await spec.func(ListTasksArgs(), CHANNEL)).content
    assert "看醫生" not in public and HIDDEN in public and f"[#{mine}]" in public


async def test_cancel_only_own_and_not_after_external_content(world: World) -> None:
    mine, other = await add(world, 1, "我的"), await add(world, 2, "別人的")
    writes = TurnWrites()
    writes.begin("s")
    spec = make_cancel_task(world.repo, writes)
    assert (await spec.func(CancelTaskArgs(id=other), DM)).is_error
    assert len(await world.repo.owned(2)) == 1
    writes.mark_external("s")
    assert (await spec.func(CancelTaskArgs(id=mine), DM)).content == EXTERNAL
    writes.begin("s")
    assert not (await spec.func(CancelTaskArgs(id=mine), DM)).is_error
    assert await world.repo.owned(1) == []


async def test_ids_are_not_reused(world: World) -> None:
    first = await add(world, 1, "a")
    await world.repo.delete(1, first)
    assert await add(world, 1, "b") > first


async def test_run_is_confirmed_as_a_schedule(world: World) -> None:
    card = (await world.confirm(BRIEF)).content
    assert "🗓 建立這個排程嗎？" in card and "> 整理台中天氣" in card and "扣點" in card
    assert "已建立排程" in (await world.create(BRIEF)).content
    [task] = await world.repo.owned(1)
    assert task.kind == RUN
    for _ in range(1):
        await world.create(BRIEF)
    assert (await world.confirm(BRIEF)).content == booking.full(RUN, 2)
    listed = (await make_list_tasks(world.repo).func(ListTasksArgs(), DM)).content
    assert "🗓 排程｜整理台中天氣" in listed


async def test_only_repeating_runs_need_renewal(
    world: World, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    assert "每 30 天要按一次續期" in (await world.confirm(BRIEF)).content
    for args in (BRIEF, ONCE | {"kind": "run"}, DAILY):
        await world.create(args)
    async with db_sessions() as session:
        rows = await session.scalars(select(ScheduledTaskRow).order_by(ScheduledTaskRow.id))
        assert [r.renew_by for r in rows] == [NOW + RENEW_EVERY, None, None]
    assert "續期" not in (await world.confirm(DAILY)).content


async def test_zero_limit_means_unlimited(world: World) -> None:
    world.limits[False] = 0
    for _ in range(7):
        assert not (await world.create(BRIEF)).is_error


async def test_watch_shows_the_source_and_starts_from_the_current_content(
    world: World, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    card = (await world.confirm(WATCHING)).content
    assert "👀 建立這個監看嗎？" in card and "**來源**：臺中市的天氣警特報" in card
    assert "每 30 分鐘檢查一次" in card and "不能當成即時的災害警報" in card and "續期" in card
    world.content = "確認後的內容"
    created = (await world.create(WATCHING)).content
    assert "已建立監看" in created and "有符合的變化會私訊使用者" in created
    async with db_sessions() as session:
        [row] = await session.scalars(select(ScheduledTaskRow))
    assert (row.kind, row.seen_text) == (WATCH, "確認後的內容")
    assert row.source_json == {"kind": "alerts", "target": "臺中市"}
    assert row.next_run_at == NOW + timedelta(minutes=30) and row.renew_by == NOW + RENEW_EVERY
    spec = make_list_tasks(world.repo)
    assert "臺中市的天氣警特報" in (await spec.func(ListTasksArgs(), DM)).content
    assert "臺中市" not in (await spec.func(ListTasksArgs(), CHANNEL)).content


async def test_too_short_interval_is_raised_and_said_on_the_card(world: World) -> None:
    wanted = WATCHING | {"every_minutes": 15}
    note = "監看目前最短每 30 分鐘一次，不能設成 15 分鐘。"
    card = (await world.confirm(wanted)).content
    assert "每 30 分鐘檢查一次" in card and f"⚠️ {note}" in card
    assert note in (await world.create(wanted)).content
    [task] = await world.repo.owned(1)
    assert task.next_run_at == NOW + timedelta(minutes=30)

    world.shortest = 15  # `/admin` 改了就生效
    card = (await world.confirm(wanted)).content
    assert "每 15 分鐘檢查一次" in card and "⚠️" not in card
    assert "最短" not in (await world.create(wanted)).content


async def test_unreadable_source_never_reaches_the_card(world: World) -> None:
    world.content = None
    page = WATCHING | {"source": "page", "target": "https://example.com/a"}
    for result in (await world.confirm(page), await world.create(page)):
        assert result.is_error and "404" in result.content
    assert await world.repo.owned(1) == []


async def test_watches_and_schedules_share_a_limit(world: World) -> None:
    for args in (BRIEF, WATCHING):
        assert not (await world.create(args)).is_error
    world.reads.clear()
    for args in (BRIEF, WATCHING):
        assert (await world.confirm(args)).content == "排程加監看最多 2 個，" + FULL
    assert world.reads == []  # 已經滿了就不用讀


@pytest.mark.parametrize(
    "bad",
    [
        {"every_minutes": 0},
        {"every_minutes": None},
        {"repeat": "daily", "time": "08:00"},
        {"time": "08:00"},
        {"source": None},
        {"target": "東京"},
        {"source": "forecast", "target": ""},
        {"source": "page", "target": "example.com"},
        {"source": "page", "target": "https://example.com/a b"},
        {"kind": "run"},
    ],
)
def test_incomplete_watches_are_rejected(bad: dict[str, Any]) -> None:
    ScheduleTaskArgs.model_validate(WATCHING)
    with pytest.raises(ValidationError):
        ScheduleTaskArgs.model_validate(WATCHING | bad)
