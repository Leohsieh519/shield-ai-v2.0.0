"""`/任務` 的「🗓 提醒與排程」頁：編輯、暫停、繼續、刪除自己的（01 §5.10、#586、#703）。

- 清單每頁 10 個；從選單選一個才看得到完整內容與按鈕，刪除不會一按就誤刪。
- 內容和私訊裡的任務一樣，在和 bot 的私訊以外不顯示（10 §6.1）。
- 「📰 每日簡報」是現成的排程範本：填好的內容可以改，送出就建立（本人自己填的，等於已經確認）。
- 「✏️ 編輯」改內容與時間；改過的內容審查通過才存。不在私訊時表單只有時間。
- 每次操作都由 `TaskManager` 在伺服器端確認本人。
"""

import datetime as dt
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.settings import Screen
from shield_ai.adapters.discord.ui import panel, theme
from shield_ai.scheduler import RUN, Resumed, Rule, TaskManager
from shield_ai.scheduler.booking import NAMES
from shield_ai.scheduler.rule import MIN_EVERY, TAIPEI
from shield_ai.scheduler.source import Source
from shield_ai.storage.scheduled_tasks import PAUSED, TaskInfo
from shield_ai.tools.builtin.schedule_task import MAX_MINUTES
from shield_ai.tools.builtin.tasks import ICONS, MAX_TEXT, when

PAGE = "schedule"
PAGE_SIZE = 10
MAX_PROMPT = 80

EMPTY = (
    "還沒有提醒、排程或監看。跟我說「明天下午三點提醒我…」「每天早上八點給我…」"
    "或「台中有大雨特報就通知我」就能建立。"
)
HIDDEN = "（在和我的私訊裡開 `/任務` 才會顯示內容）"
OFF = "⚠️ 提醒與排程目前關閉，下面的都不會執行；重新開啟後會繼續。"
PAUSED_NOTICE = "⏸ 已暫停。"
RESUMED = "▶ 已繼續，從下一次開始執行。"
DELETED = "🗑 已刪除。"
PAST = "這個只執行一次，時間已經過了。需要的話請刪除後重新建立。"
GONE = "這個任務已經結束或刪除了。"
CREATED = "✅ 已建立，時間到會私訊你。扣點和一般提問相同；不需要時按「刪除」。"
BAD_TIME = "看不懂這個時間，請用 24 小時制，例如 `08:00`。"
BAD_DATE = "看不懂這個日期，請用像 `2027-01-05` 這樣的寫法。"
BAD_EVERY = f"間隔要填 {MIN_EVERY} 到 {MAX_MINUTES} 的分鐘數，例如 `60`。"
EDITED = "✅ 已儲存。"
WEEKDAYS = "一二三四五六日"
EVERY_DAY, WORKDAYS = "daily", "workdays"


def brief(city: str | None) -> str:
    """每日簡報的預設內容。"""
    place = f"{city}今天的天氣" if city else "台灣各地今天的天氣"
    return (
        "幫我整理今天的簡報：\n"
        f"1. {place}，有警特報時寫在最前面\n"
        "2. 台灣今天最重要的三則新聞，每則一句話，附來源\n"
        "3. 今天適合注意的一件事（例如要帶傘、氣溫變化大）\n"
        "用條列，簡短就好。"
    )


Back = Callable[[], Awaitable[ui.LayoutView]]
Callback = Callable[[discord.Interaction], Coroutine[Any, Any, None]]


def _when(task: TaskInfo) -> str:
    if task.next_run_at is None:
        return "只有一次" if task.status == PAUSED else "正在執行"
    return when(Rule.model_validate(task.rule), task.next_run_at, task.timezone)


def _line(task: TaskInfo, *, dm: bool) -> str:
    text = " ".join(task.prompt.split())
    if len(text) > MAX_PROMPT:
        text = text[: MAX_PROMPT - 1] + "…"
    content = f"：{discord.utils.escape_markdown(text)}" if dm else ""
    paused = " ・ ⏸ 已暫停" if task.status == PAUSED else ""
    return (
        f"{ICONS[task.kind]} **#{task.id} {NAMES[task.kind]}**{content}\n-# {_when(task)}{paused}"
    )


def _detail(task: TaskInfo, *, dm: bool) -> str:
    content = "\n".join(f"> {row}" for row in task.prompt.splitlines()) if dm else HIDDEN
    lines = [
        f"## {ICONS[task.kind]} #{task.id} {NAMES[task.kind]}",
        content,
        f"**時間**：{_when(task)}",
    ]
    if task.source is not None and dm:
        label = discord.utils.escape_markdown(Source.model_validate(task.source).label)
        lines.insert(2, f"**來源**：{label}")
    if task.status == PAUSED:
        lines.append(f"**狀態**：⏸ 已暫停（{task.pause_reason}）")
    elif task.next_run_at is not None:
        lines.append(f"**下一次**：{discord.utils.format_dt(task.next_run_at, 'R')}")
    if task.renew_by is not None and task.status != PAUSED:
        lines.append(f"-# {discord.utils.format_dt(task.renew_by, 'D')} 前要續期，到時會私訊問你。")
    return "\n".join(lines)


def _time(text: str) -> dt.time | None:
    try:
        return dt.datetime.strptime(text.strip(), "%H:%M").time()
    except ValueError:
        return None


class BriefModal(ui.Modal, title="每日簡報"):
    def __init__(self, view: "SchedulePanel", city: str | None) -> None:
        super().__init__()
        self._view = view
        self.time: ui.TextInput[BriefModal] = ui.TextInput(
            label="幾點（24 小時制）", default="08:00", max_length=5
        )
        self.days: ui.Select[BriefModal] = ui.Select(
            options=[
                discord.SelectOption(label="每天", value=EVERY_DAY, default=True),
                discord.SelectOption(label="週一到週五", value=WORKDAYS),
            ]
        )
        self.text: ui.TextInput[BriefModal] = ui.TextInput(
            label="要整理什麼（可以改）",
            style=discord.TextStyle.paragraph,
            default=brief(city),
            max_length=MAX_TEXT,
        )
        self.add_item(self.time)
        self.add_item(ui.Label(text="哪幾天", component=self.days))
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        time = _time(self.time.value)
        if time is None:
            await interaction.response.send_message(BAD_TIME, ephemeral=True)
            return
        weekdays = (0, 1, 2, 3, 4) if self.days.values == [WORKDAYS] else ()
        await self._view.book(interaction, self.text.value, Rule(time=time, weekdays=weekdays))


class EditModal(ui.Modal):
    """改一個任務；欄位依時間規則的種類，不在私訊時沒有內容那一欄。"""

    def __init__(self, view: "SchedulePanel", task: TaskInfo, *, dm: bool) -> None:
        super().__init__(title=f"編輯{NAMES[task.kind]} #{task.id}")
        self._view, self._task, self._dm = view, task, dm
        self._rule = rule = Rule.model_validate(task.rule)
        self.text: ui.TextInput[EditModal] = ui.TextInput(
            label="想知道什麼變化" if rule.every else "內容",
            style=discord.TextStyle.paragraph,
            default=task.prompt,
            max_length=MAX_TEXT,
        )
        self.every: ui.TextInput[EditModal] = ui.TextInput(
            label="每幾分鐘檢查一次", default=str(rule.every or ""), max_length=5
        )
        self.date: ui.TextInput[EditModal] = ui.TextInput(
            label="日期（年-月-日）", default=str(rule.date or ""), max_length=10
        )
        place = "24 小時制" if task.timezone == TAIPEI else task.timezone
        self.time: ui.TextInput[EditModal] = ui.TextInput(
            label=f"時間（{place}）",
            default=f"{rule.time:%H:%M}" if rule.time else "",
            max_length=5,
        )
        self.days: ui.Select[EditModal] = ui.Select(
            options=[
                discord.SelectOption(
                    label=f"星期{name}", value=str(n), default=n in (rule.weekdays or range(7))
                )
                for n, name in enumerate(WEEKDAYS)
            ],
            max_values=7,
        )
        if dm:
            self.add_item(self.text)
        if rule.every is not None:
            self.add_item(self.every)
            return
        if rule.date is not None:
            self.add_item(self.date)
        self.add_item(self.time)
        if rule.date is None:
            self.add_item(ui.Label(text="哪幾天（全選 = 每天）", component=self.days))

    def _parsed(self) -> Rule | str:
        """填好的時間規則；看不懂時回傳說明。"""
        old = self._rule
        if old.every is not None:
            text = self.every.value.strip()
            minutes = int(text) if text.isdecimal() else 0
            return Rule(every=minutes) if MIN_EVERY <= minutes <= MAX_MINUTES else BAD_EVERY
        time = _time(self.time.value)
        if time is None or old.time is None:
            return BAD_TIME
        if time == old.time.replace(second=0):
            time = old.time  # 「幾分鐘後」建立的有秒數，表單上看不到
        if old.date is None:
            days = tuple(sorted(int(v) for v in self.days.values))
            return Rule(time=time, weekdays=() if len(days) == 7 else days)
        try:
            date = dt.datetime.strptime(self.date.value.strip(), "%Y-%m-%d").date()
        except ValueError:
            return BAD_DATE
        return Rule(time=time, date=date)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        rule = self._parsed()
        if isinstance(rule, str):
            await interaction.response.send_message(rule, ephemeral=True)
            return
        text = self.text.value.strip() if self._dm else ""
        changed = text if text and text != self._task.prompt else None
        await self._view.edit(interaction, self._task.id, changed, rule)


class SchedulePanel(ui.LayoutView):
    """按的人自己的提醒與排程。"""

    def __init__(
        self, tasks: TaskManager, screen: Screen, user_id: int, dm: bool, back: Back
    ) -> None:
        """`screen` 審查編輯後的內容；`back` 回到「進行中的任務」。"""
        super().__init__(timeout=panel.TIMEOUT_S)
        self._screen = screen
        self._tasks, self._user_id, self._dm, self._back = tasks, user_id, dm, back
        self._page = 0
        self._selected: int | None = None
        self._notice: str | None = None

    async def render(self) -> "SchedulePanel":
        self.clear_items()
        tasks = list(await self._tasks.listed(self._user_id))
        chosen = next((t for t in tasks if t.id == self._selected), None)
        items = await self._list(tasks) if chosen is None else self._one(chosen)
        if self._notice:
            items.insert(1, ui.TextDisplay(f"-# {self._notice}"))
            self._notice = None
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))
        return self

    async def _list(self, tasks: list[TaskInfo]) -> list[ui.Item[Any]]:
        pages = max(1, -(-len(tasks) // PAGE_SIZE))
        self._page = min(self._page, pages - 1)
        shown = tasks[self._page * PAGE_SIZE :][:PAGE_SIZE]
        items: list[ui.Item[Any]] = [ui.TextDisplay(f"## 🗓 提醒與排程（{len(tasks)} 個）")]
        enabled = await self._tasks.enabled(self._user_id)
        if not enabled:
            items.append(ui.TextDisplay(OFF))
        items.append(ui.TextDisplay("\n".join(_line(t, dm=self._dm) for t in shown) or EMPTY))
        if shown and not self._dm:
            items.append(ui.TextDisplay(f"-# {HIDDEN}"))
        if shown:
            select = ui.Select[SchedulePanel](
                placeholder="選一個來編輯、暫停或刪除…",
                custom_id=panel.encode("tasks", PAGE, "pick"),
                options=[
                    discord.SelectOption(
                        label=f"#{t.id} {NAMES[t.kind]}",
                        value=str(t.id),
                        description=_when(t)[:100],
                        emoji=ICONS[t.kind],
                    )
                    for t in shown
                ],
            )
            select.callback = self._pick  # type: ignore[method-assign]
            items.append(ui.ActionRow(select))
        bottom = [self._button("back", "進行中的任務", "📋", self._leave)]
        if enabled:
            bottom.append(self._button("brief", "每日簡報", "📰", self._brief))
        if pages > 1:
            last = pages - 1
            bottom += [
                self._button("prev", "上一頁", "◀", self._turn(-1), disabled=self._page == 0),
                self._button("next", "下一頁", "▶", self._turn(1), disabled=self._page == last),
            ]
        items.append(ui.ActionRow(*bottom))
        return items

    def _one(self, task: TaskInfo) -> list[ui.Item[Any]]:
        running = task.status != PAUSED and task.next_run_at is None
        if task.status == PAUSED:
            switch = self._button("resume", "繼續", "▶️", self._resume(task.id), style="success")
        else:
            switch = self._button("pause", "暫停", "⏸️", self._pause(task.id), disabled=running)
        return [
            ui.TextDisplay(_detail(task, dm=self._dm)),
            ui.ActionRow(
                self._button("edit", "編輯", "✏️", self._edit(task), disabled=running),
                switch,
                self._button("delete", "刪除", "🗑", self._delete(task.id), style="danger"),
                self._button("list", "回清單", "↩️", self._unpick),
            ),
        ]

    def _button(
        self,
        action: str,
        label: str,
        emoji: str,
        callback: Callback,
        *,
        style: str = "secondary",
        disabled: bool = False,
    ) -> ui.Button[Any]:
        button = ui.Button[SchedulePanel](
            label=label,
            emoji=emoji,
            style=discord.ButtonStyle[style],
            custom_id=panel.encode("tasks", PAGE, action),
            disabled=disabled,
        )
        button.callback = callback  # type: ignore[method-assign,assignment]
        return button

    async def _update(self, interaction: discord.Interaction, notice: str | None = None) -> None:
        self._notice = notice
        await interaction.response.edit_message(view=await self.render())

    async def _pick(self, interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        # 不是本人的編號在 `render` 找不到，會留在清單
        self._selected = int((data.get("values") or ["0"])[0])
        await self._update(interaction)

    async def _unpick(self, interaction: discord.Interaction) -> None:
        self._selected = None
        await self._update(interaction)

    async def _leave(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=await self._back())

    async def _brief(self, interaction: discord.Interaction) -> None:
        booking = self._tasks.booking
        if reason := await booking.refusal(self._user_id, RUN):
            await self._update(interaction, reason)
            return
        city = (await booking.profile(self._user_id)).city
        await interaction.response.send_modal(BriefModal(self, city))

    async def book(self, interaction: discord.Interaction, text: str, rule: Rule) -> None:
        """建立後顯示那一個，讓本人看到內容與下一次的時間。"""
        booked = await self._tasks.booking.create(self._user_id, RUN, text, rule)
        if isinstance(booked, str):
            await self._update(interaction, booked)
            return
        self._selected = booked.id
        await self._update(interaction, CREATED)

    def _edit(self, task: TaskInfo) -> Callback:
        async def edit(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(EditModal(self, task, dm=self._dm))

        return edit

    async def edit(
        self, interaction: discord.Interaction, task_id: int, text: str | None, rule: Rule
    ) -> None:
        """`text` 是 None 時內容沒改，不用再審查。"""
        await interaction.response.defer()  # 審查可能超過 Discord 的 3 秒回應期限
        reason = await self._screen(interaction, text) if text else None
        if reason is None:
            reason = await self._tasks.booking.edit(self._user_id, task_id, text, rule)
        self._notice = reason or EDITED
        await interaction.edit_original_response(view=await self.render())

    def _turn(self, step: int) -> Callback:
        async def turn(interaction: discord.Interaction) -> None:
            self._page = max(0, self._page + step)
            await self._update(interaction)

        return turn

    def _pause(self, task_id: int) -> Callback:
        async def pause(interaction: discord.Interaction) -> None:
            done = await self._tasks.pause(self._user_id, task_id)
            await self._update(interaction, PAUSED_NOTICE if done else GONE)

        return pause

    def _resume(self, task_id: int) -> Callback:
        async def resume(interaction: discord.Interaction) -> None:
            result = await self._tasks.resume(self._user_id, task_id)
            notices = {Resumed.OK: RESUMED, Resumed.PAST: PAST, Resumed.GONE: GONE}
            await self._update(interaction, notices[result])

        return resume

    def _delete(self, task_id: int) -> Callback:
        async def delete(interaction: discord.Interaction) -> None:
            done = await self._tasks.delete(self._user_id, task_id)
            self._selected = None
            await self._update(interaction, DELETED if done else GONE)

        return delete
