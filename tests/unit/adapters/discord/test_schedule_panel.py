"""`/任務` 的「🗓 提醒與排程」頁（#586）：只看得到、動得了本人的。"""

import json
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.schedule_panel import (
    BAD_DATE,
    BAD_EVERY,
    BAD_TIME,
    CREATED,
    DELETED,
    EDITED,
    EMPTY,
    GONE,
    HIDDEN,
    OFF,
    PAST,
    RESUMED,
    BriefModal,
    EditModal,
    SchedulePanel,
)
from shield_ai.adapters.discord.tasks_panel import TasksPanel
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.control.access import Decision
from shield_ai.control.flags import LayeredFlags
from shield_ai.control.quotas import WATCH_MINUTES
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
from shield_ai.scheduler.booking import CHANGED
from shield_ai.scheduler.booking import PAST as PAST_TIME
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
        self.shortest = 30
        self.refused: str | None = None
        self.screened: list[str] = []
        self.manager = TaskManager(self.repo, self.flags, booking, clock=lambda: self.now)

    async def check(self, user_id: int, guild_id: int | None, channel_id: int) -> Decision:
        return Decision(True)

    async def screen(self, interaction: Any, text: str) -> str | None:
        self.screened.append(text)
        return self.refused

    async def limit(self, user_id: int, key: str) -> int:
        if key == WATCH_MINUTES:
            return self.shortest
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
        return await SchedulePanel(self.manager, self.screen, 1, dm, back).render()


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
        return dumped(
            await TasksPanel(lister, stopper, 1, True, world.manager, world.screen).render()
        )

    assert "提醒與排程（0）" in await opened()
    # 功能關閉、也沒有任務：不顯示；有任務時還是要能刪除
    await world.flags.set("global", 0, "proactive", False, actor_id=9, reason=None)
    assert "提醒與排程" not in await opened()
    await world.add()
    assert "提醒與排程（1）" in await opened()

    main = await TasksPanel(lister, stopper, 1, True, world.manager, world.screen).render()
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


async def open_edit(world: World, task_id: int, *, dm: bool = True) -> EditModal:
    view = await press(await world.panel(dm=dm), "pick", str(task_id))
    send = AsyncMock()
    await find(view, "edit").callback(SimpleNamespace(response=SimpleNamespace(send_modal=send)))
    assert send.await_args is not None
    modal = send.await_args.args[0]
    assert isinstance(modal, EditModal)
    for field in (modal.text, modal.every, modal.date, modal.time):
        field._value = str(field.default)
    modal.days._values = [o.value for o in modal.days.options if o.default]
    return modal


async def save(modal: EditModal) -> tuple[AsyncMock, str]:
    """送出；回傳 interaction 與更新後的面板文字（沒更新是空的）。"""
    interaction = AsyncMock()
    await modal.on_submit(interaction)
    shown = interaction.edit_original_response.await_args
    return interaction, dumped(shown.kwargs["view"]) if shown else ""


async def test_edit_repeating_task(world: World) -> None:
    task_id = await world.add(renew_by=NOW + RENEW_EVERY)
    modal = await open_edit(world, task_id)
    assert (modal.text.default, modal.time.default) == ("吃藥", "10:00")
    assert len(modal.days._values) == 7  # 每天 = 全選
    modal.text._value, modal.time._value, modal.days._values = "喝水", " 8:30 ", ["4", "0"]
    interaction, text = await save(modal)
    interaction.response.defer.assert_awaited_once()
    assert EDITED in text and "喝水" in text and "每週一、五 08:30" in text
    [task] = await world.repo.owned(1)
    # 12/24 是星期四：下一次是星期五 08:30
    assert task.next_run_at == datetime(2026, 12, 25, 0, 30, tzinfo=UTC)
    assert world.screened == ["喝水"] and task.renew_by == NOW + RENEW_EVERY


async def test_edit_one_time_task(world: World) -> None:
    # 「幾分鐘後」建立的有秒數：只改內容時，時間要完全一樣
    task_id = await world.add(Rule(date=ONCE.date, time=time(10, 0, 40)))
    [before] = await world.repo.owned(1)
    modal = await open_edit(world, task_id)
    modal.text._value = "喝水"
    assert EDITED in (await save(modal))[1]
    [task] = await world.repo.owned(1)
    assert (task.prompt, task.rule, task.next_run_at) == ("喝水", before.rule, before.next_run_at)

    modal = await open_edit(world, task_id)
    modal.date._value = "2026-12-30"
    await save(modal)
    [task] = await world.repo.owned(1)
    assert task.next_run_at == datetime(2026, 12, 30, 2, 0, 40, tzinfo=UTC)
    modal.date._value = "2026-12-01"
    assert PAST_TIME in (await save(modal))[1]
    assert (await world.repo.owned(1))[0].next_run_at == task.next_run_at
    assert world.screened == ["喝水"]  # 內容沒改就不用再審查


async def test_edit_watch_interval(world: World) -> None:
    task_id = await world.add(Rule(every=60), kind=WATCH, text="有缺額就通知")
    modal = await open_edit(world, task_id)
    world.now = NOW + timedelta(minutes=50)
    modal.text._value = "有新缺額就通知"
    await save(modal)
    [task] = await world.repo.owned(1)
    assert task.next_run_at == NOW + timedelta(minutes=60)  # 只改內容不會延後檢查
    modal.every._value = "15"
    assert "最短每 30 分鐘一次" in (await save(modal))[1]
    world.shortest = 15
    assert "每 15 分鐘檢查一次" in (await save(modal))[1]
    [task] = await world.repo.owned(1)
    assert task.next_run_at == world.now + timedelta(minutes=15)


@pytest.mark.parametrize(
    ("rule", "field", "value", "message"),
    [
        (DAILY, "time", "25:00", BAD_TIME),
        (ONCE, "date", "12/30", BAD_DATE),
        (Rule(every=60), "every", "9", BAD_EVERY),
        (Rule(every=60), "every", "99999", BAD_EVERY),
        (Rule(every=60), "every", "一小時", BAD_EVERY),
    ],
)
async def test_edit_bad_input_saves_nothing(
    world: World, rule: Rule, field: str, value: str, message: str
) -> None:
    modal = await open_edit(world, await world.add(rule))
    getattr(modal, field)._value = value
    interaction, _ = await save(modal)
    interaction.response.send_message.assert_awaited_once_with(message, ephemeral=True)
    assert (await world.repo.owned(1))[0].rule == rule.model_dump(mode="json")


async def test_edit_refused_text_is_not_saved(world: World) -> None:
    modal = await open_edit(world, await world.add())
    modal.text._value, modal.time._value = "違規內容", "08:00"
    world.refused = "不符合使用規範"
    _, text = await save(modal)
    [task] = await world.repo.owned(1)
    assert "不符合使用規範" in text and "違規內容" not in text
    assert (task.prompt, task.rule) == ("吃藥", DAILY.model_dump(mode="json"))


async def test_edit_keeps_paused_and_respects_state(world: World) -> None:
    task_id = await world.add()
    await world.manager.pause(1, task_id)
    modal = await open_edit(world, task_id)
    modal.time._value = "08:00"
    await save(modal)
    [task] = await world.repo.owned(1)
    assert (task.status, task.rule["time"]) == ("paused", "08:00:00")
    # 不是本人的、已經刪除的都改不到
    assert await world.manager.booking.edit(2, task_id, "x", DAILY) == CHANGED
    await world.repo.delete(1, task_id)
    assert CHANGED in (await save(modal))[1]


async def test_running_one_time_task_cannot_be_edited(world: World) -> None:
    task_id = await world.add(ONCE)
    modal = await open_edit(world, task_id)
    [before] = await world.repo.owned(1)
    [due] = await world.repo.due(REMIND, NOW + timedelta(hours=1))
    assert await world.repo.claim(due, None)
    assert find(await press(await world.panel(), "pick", str(task_id)), "edit").disabled
    assert CHANGED in (await save(modal))[1]
    # 檢查之後才開始執行的，寫入時也會擋下
    assert before.next_run_at is not None
    assert not await world.repo.edit_owned(1, before, "x", before.rule, before.next_run_at)


async def test_edit_outside_dm_has_no_content(world: World) -> None:
    modal = await open_edit(world, await world.add(text="私人的事"), dm=False)
    assert "私人的事" not in json.dumps(modal.to_dict(), ensure_ascii=False)
    modal.time._value = "08:00"
    await save(modal)
    [task] = await world.repo.owned(1)
    assert (task.prompt, task.rule["time"]) == ("私人的事", "08:00:00")
