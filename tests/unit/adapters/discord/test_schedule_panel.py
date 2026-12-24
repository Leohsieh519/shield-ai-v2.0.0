"""`/任務` 的「🗓 提醒與排程」頁（#586）：只看得到、動得了本人的。"""

import json
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.schedule_panel import (
    BAD_TIME,
    CREATED,
    DELETED,
    EMPTY,
    GONE,
    HIDDEN,
    OFF,
    PAST,
    RESUMED,
    BriefModal,
    SchedulePanel,
)
from shield_ai.adapters.discord.tasks_panel import TasksPanel
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.control.access import Decision
from shield_ai.control.flags import LayeredFlags
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore
from shield_ai.scheduler import (
    REMIND,
    RENEW_EVERY,
    RUN,
    WATCH,
    Booking,
    Rule,
    TaskManager,
    zone,
)
from shield_ai.scheduler.manager import BY_USER
from shield_ai.storage.flags import FlagRepo
from shield_ai.storage.scheduled_tasks import ScheduledTaskRepo

NOW = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)
"""台灣時間 09:00。"""
DAILY = Rule(time=time(10))
ONCE = Rule(date=date(2026, 12, 24), time=time(10))


class World:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.repo = ScheduledTaskRepo(sessions)
        self.flags = LayeredFlags(FlagRepo(sessions), defaults={})
        self.now = NOW
        self.profiles = ProfileStore(sessions)
        self.max = 5
        booking = Booking(
            self.repo, self, Incognito(), self.profiles, self.limit, clock=lambda: self.now
        )
        self.manager = TaskManager(self.repo, self.flags, booking, clock=lambda: self.now)

    async def check(self, user_id: int, guild_id: int | None, channel_id: int) -> Decision:
        return Decision(True)

    async def limit(self, user_id: int, key: str) -> int:
        return self.max

    async def add(
        self,
        rule: Rule = DAILY,
        *,
        user_id: int = 1,
        kind: str = REMIND,
        text: str = "吃藥",
        renew_by: datetime | None = None,
    ) -> int:
        at = rule.next_after(NOW, zone("Asia/Taipei"))
        assert at is not None
        data = rule.model_dump(mode="json")
        return await self.repo.add(user_id, kind, text, data, "Asia/Taipei", at, NOW, renew_by)

    async def panel(self, *, dm: bool = True) -> SchedulePanel:
        back = AsyncMock(return_value="進行中")
        return await SchedulePanel(self.manager, 1, dm, back).render()


@pytest.fixture
def world(db_sessions: async_sessionmaker[AsyncSession]) -> World:
    return World(db_sessions)


def dumped(view: Any) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


def find(view: Any, action: str) -> Any:
    suffix = f"schedule.{action}"
    [found] = [c for c in view.walk_children() if getattr(c, "custom_id", "").endswith(suffix)]
    return found


async def press(view: Any, action: str, *values: str) -> Any:
    """按下去，回傳更新後的面板。"""
    edit = AsyncMock()
    interaction = SimpleNamespace(
        data={"values": list(values)}, response=SimpleNamespace(edit_message=edit)
    )
    await find(view, action).callback(interaction)
    edit.assert_awaited_once()
    assert edit.await_args is not None
    return edit.await_args.kwargs["view"]


async def test_lists_only_own_tasks(world: World) -> None:
    await world.add(text="*吃藥*")
    await world.add(ONCE, kind=RUN, text="整理新聞")
    await world.add(user_id=2, text="別人的")
    text = dumped(await world.panel())
    assert "（2 個）" in text and "\\\\*吃藥\\\\*" in text and "整理新聞" in text
    assert "每天 10:00" in text and "別人的" not in text and OFF not in text


async def test_pause_and_resume(world: World) -> None:
    task_id = await world.add()
    view = await press(await world.panel(), "pick", str(task_id))
    view = await press(view, "pause")
    [task] = await world.repo.owned(1)
    assert (task.status, task.pause_reason) == ("paused", BY_USER) and BY_USER in dumped(view)
    world.now = NOW + timedelta(days=3)
    assert RESUMED in dumped(await press(view, "resume"))
    [task] = await world.repo.owned(1)
    # 暫停期間錯過的不補做
    assert (task.status, task.next_run_at) == ("active", NOW + timedelta(days=3, hours=1))


async def test_resume_restarts_the_renewal_period(world: World) -> None:
    """到期暫停的從這裡繼續時也要續期，不然下一輪又會暫停。"""
    task_id = await world.add(kind=RUN, renew_by=NOW)
    await world.repo.renewal_asked(task_id, NOW, NOW)
    assert await world.repo.expire(NOW, "到期")
    await press(await press(await world.panel(), "pick", str(task_id)), "resume")
    [task] = await world.repo.owned(1)
    assert task.renew_by == NOW + RENEW_EVERY and not await world.repo.expire(NOW, "到期")


async def test_past_one_time_task_cannot_resume(world: World) -> None:
    task_id = await world.add(ONCE)
    await world.repo.pause(task_id, "做到一半")
    world.now = NOW + timedelta(days=1)
    view = await press(await press(await world.panel(), "pick", str(task_id)), "resume")
    assert PAST in dumped(view) and "做到一半" in dumped(view)


async def test_running_one_time_task_cannot_pause(world: World) -> None:
    task_id = await world.add(ONCE)
    [due] = await world.repo.due(REMIND, NOW + timedelta(hours=1))
    assert await world.repo.claim(due, None)
    view = await press(await world.panel(), "pick", str(task_id))
    assert find(view, "pause").disabled and "正在執行" in dumped(view)
    assert not await world.manager.pause(1, task_id)


async def test_delete(world: World) -> None:
    task_id = await world.add()
    view = await press(await press(await world.panel(), "pick", str(task_id)), "delete")
    assert DELETED in dumped(view) and EMPTY in dumped(view)
    assert not await world.repo.owned(1)


async def test_task_that_ended_meanwhile(world: World) -> None:
    task_id = await world.add()
    view = await press(await world.panel(), "pick", str(task_id))
    await world.repo.delete(1, task_id)
    view = await press(view, "pause")
    assert GONE in dumped(view) and EMPTY in dumped(view)


async def test_others_tasks_cannot_be_touched(world: World) -> None:
    other = await world.add(user_id=2, text="別人的")
    await world.add()
    # 偽造的編號：留在清單，看不到內容
    view = await press(await world.panel(), "pick", str(other))
    assert "別人的" not in dumped(view) and find(view, "pick")
    assert not await world.manager.pause(1, other)
    assert not await world.manager.delete(1, other)
    await world.repo.pause(other, "x")
    assert (await world.manager.resume(1, other)).value == "gone"


async def test_content_hidden_outside_dm(world: World) -> None:
    task_id = await world.add(text="私人的事")
    view = await world.panel(dm=False)
    assert "私人的事" not in dumped(view) and HIDDEN in dumped(view)
    view = await press(view, "pick", str(task_id))
    assert "私人的事" not in dumped(view) and HIDDEN in dumped(view)
    assert not find(view, "pause").disabled


async def test_many_long_tasks_fit_and_turn_pages(world: World) -> None:
    for _ in range(25):
        await world.add(Rule(time=time(10), weekdays=(0, 1, 2, 3, 4, 5)), text="*" * 500)
    view = await world.panel()
    assert within_limits(view) and find(view, "prev").disabled
    view = await press(await press(view, "next"), "next")
    assert find(view, "next").disabled and len(find(view, "pick").options) == 5
    assert within_limits(await press(view, "pick", "25"))


async def test_shows_when_turned_off(world: World) -> None:
    await world.add()
    await world.flags.set("user", 1, "proactive", False, actor_id=1, reason=None)
    assert OFF in dumped(await world.panel())


async def test_entry_button_in_tasks_panel(world: World) -> None:
    async def lister(user_id: int, dm: bool) -> list[Any]:
        return []

    async def stopper(user_id: int, session_id: str) -> bool:
        return False

    async def opened() -> str:
        return dumped(await TasksPanel(lister, stopper, 1, True, world.manager).render())

    assert "提醒與排程（0）" in await opened()
    # 功能關閉、也沒有任務：不顯示；有任務時還是要能刪除
    await world.flags.set("global", 0, "proactive", False, actor_id=9, reason=None)
    assert "提醒與排程" not in await opened()
    await world.add()
    assert "提醒與排程（1）" in await opened()

    main = await TasksPanel(lister, stopper, 1, True, world.manager).render()
    edit = AsyncMock()
    [button] = [
        c for c in main.walk_children() if getattr(c, "custom_id", "").endswith("list.schedule")
    ]
    await button.callback(SimpleNamespace(response=SimpleNamespace(edit_message=edit)))  # type: ignore[attr-defined]
    assert edit.await_args is not None
    assert await press(edit.await_args.kwargs["view"], "back") is main


async def open_brief(view: Any) -> BriefModal:
    send = AsyncMock()
    await find(view, "brief").callback(SimpleNamespace(response=SimpleNamespace(send_modal=send)))
    assert send.await_args is not None
    modal = send.await_args.args[0]
    assert isinstance(modal, BriefModal)
    return modal


async def submit(modal: BriefModal, time_text: str, days: str, text: str) -> AsyncMock:
    modal.time._value, modal.text._value = time_text, text
    modal.days._values = [days]
    response = AsyncMock()
    await modal.on_submit(SimpleNamespace(response=response))  # type: ignore[arg-type]
    return response


async def test_brief_template_creates_a_run(world: World) -> None:
    await world.profiles.update(1, city="台中", timezone="Asia/Tokyo")
    modal = await open_brief(await world.panel())
    assert "台中今天的天氣" in str(modal.text.default)
    assert len(str(modal.text.default)) <= 500
    response = await submit(modal, " 7:30 ", "workdays", "整理新聞")
    text = dumped(response.edit_message.await_args.kwargs["view"])
    assert CREATED in text and "每週一、二、三、四、五 07:30" in text and "整理新聞" in text
    [task] = await world.repo.owned(1)
    # 12/24 是星期四，東京 07:30 已經過了：下一次是星期五
    assert (task.kind, task.next_run_at) == (RUN, datetime(2026, 12, 24, 22, 30, tzinfo=UTC))
    assert task.renew_by == NOW + RENEW_EVERY


async def test_brief_bad_time_creates_nothing(world: World) -> None:
    modal = await open_brief(await world.panel())
    response = await submit(modal, "25:00", "daily", "整理新聞")
    response.send_message.assert_awaited_once_with(BAD_TIME, ephemeral=True)
    assert not await world.repo.owned(1)


async def test_brief_respects_limit_and_switch(world: World) -> None:
    modal = await open_brief(await world.panel())
    world.max = 1
    await world.add(kind=RUN)
    # 填寫時剛好到上限：送出時再檢查一次
    response = await submit(modal, "08:00", "daily", "整理新聞")
    assert "最多 1 個" in dumped(response.edit_message.await_args.kwargs["view"])
    # 一開始就到上限：不開表單，直接說明
    assert "最多 1 個" in dumped(await press(await world.panel(), "brief"))
    assert len(await world.repo.owned(1)) == 1
    await world.flags.set("user", 1, "proactive", False, actor_id=1, reason=None)
    assert "每日簡報" not in dumped(await world.panel())


async def test_watch_shows_its_source_only_in_dm(world: World) -> None:
    task_id = await world.repo.add(
        1,
        WATCH,
        "有缺額就通知",
        Rule(every=60).model_dump(mode="json"),
        "Asia/Taipei",
        NOW + timedelta(hours=1),
        NOW,
        source={"kind": "page", "target": "https://example.com/jobs"},
        seen="",
    )
    shown = dumped(await press(await world.panel(), "pick", str(task_id)))
    assert "👀" in shown and "每 1 小時檢查一次" in shown and "example.com" in shown
    hidden = dumped(await press(await world.panel(dm=False), "pick", str(task_id)))
    assert "example.com" not in hidden and "有缺額" not in hidden
