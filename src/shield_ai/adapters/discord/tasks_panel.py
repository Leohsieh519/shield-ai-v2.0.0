"""`/任務` 面板：自己進行中的任務，可以跳到卡片、停止（07 §10、11 §1.6，#290）。

- 列出執行中、等你回答、等你核准、已暫停的任務，新的在前；提醒與排程在 `schedule_panel.py`。
- 「⏹ 停止」由 app 層重新讀 DB 確認狀態與本人（伺服器端檢查），再照狀態停止。
- 和 bot 私訊裡的任務，在私訊以外開面板時不顯示問題內容（10 §6.1，和 `/記憶` 一樣）。
- 前綴指令 `&任務` 不能回 ephemeral，先回一顆「🔒 開啟（只有你看得到）」（07 §10）。

面板本身是 ephemeral：15 分鐘內有效，之後重新開啟即可。
"""

import re
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.schedule_panel import SchedulePanel
from shield_ai.adapters.discord.settings import Screen
from shield_ai.adapters.discord.ui import ids, panel, theme
from shield_ai.scheduler import TaskManager
from shield_ai.storage.sessions import APPROVAL, PAUSED, RUNNING, WAITING

PANEL = "tasks"
OPEN = "tasks"
"""`&任務` 的「🔒 開啟」按鈕的動作名稱（`sa:1:tasks:tasks:`）。"""
MAX_ROWS = 10
"""一次最多列幾個：每列 3 個元件，加上標題與說明不會超過一則訊息 40 個的上限。"""
MAX_QUESTION = 80
TAIPEI = timezone(timedelta(hours=8))

STATUS = {
    RUNNING: ("⏳", "執行中"),
    WAITING: ("❓", "等你回答"),
    APPROVAL: ("🛡", "等你核准"),
    PAUSED: ("⏸", "已暫停"),
}

OPEN_PROMPT = "📋 任務清單只有你看得到，按下面的按鈕開啟。"
EMPTY = "目前沒有進行中的任務。"
NO_CARD = "卡片在原本的回覆裡"
DM_HIDDEN = "（私訊裡的任務：在和我的私訊裡開 `/任務` 才會顯示內容）"
STOPPED = "⏹ 已停止。"
RUNNING_STOPPED = "⏹ 已要求停止，做完目前這一步就會停。"
ALREADY_ENDED = "這個任務已經結束了。"


@dataclass(frozen=True, slots=True)
class TaskRow:
    session_id: str
    status: str
    """`sessions.status`（`RUNNING`、`WAITING`、`APPROVAL`、`PAUSED`）。"""
    question: str | None
    """None：私訊裡的任務，在私訊以外不顯示內容。"""
    created_at: datetime
    card_url: str | None
    """卡片的訊息連結；寫在 interaction 回覆上的卡片沒有記位置，是 None。"""


TaskLister = Callable[[int, bool], Awaitable[list[TaskRow]]]
"""`(user_id, 是不是在 bot 私訊裡)` → 這個人進行中的任務，新的在前。"""
TaskStopper = Callable[[int, str], Awaitable[bool]]
"""`(按的人, session_id)` → 停止；不是本人、或已經結束時回傳 False。"""
PanelOpener = Callable[[discord.Interaction], Awaitable[None]]
Callback = Callable[[discord.Interaction], Coroutine[Any, Any, None]]


def _line(row: TaskRow) -> str:
    emoji, label = STATUS.get(row.status, ("•", row.status))
    if row.question is None:
        question = DM_HIDDEN
    else:
        text = " ".join(row.question.split())
        if len(text) > MAX_QUESTION:
            text = text[: MAX_QUESTION - 1] + "…"
        question = discord.utils.escape_markdown(text) or "（沒有文字）"
    started = row.created_at.astimezone(TAIPEI).strftime("%m/%d %H:%M")
    where = f"[跳到卡片]({row.card_url})" if row.card_url else NO_CARD
    return f"{emoji} **{label}** ・ {question}\n-# {started} 開始 ・ {where}"


class TasksPanel(ui.LayoutView):
    """按的人自己的任務。"""

    def __init__(
        self,
        lister: TaskLister,
        stopper: TaskStopper,
        user_id: int,
        dm: bool,
        scheduled: TaskManager | None = None,
        screen: Screen | None = None,
    ) -> None:
        super().__init__(timeout=panel.TIMEOUT_S)
        self._lister, self._stopper = lister, stopper
        self._user_id, self._dm = user_id, dm
        self._scheduled, self._screen = scheduled, screen
        self._notice: str | None = None
        self._stopping: set[str] = set()
        """這個面板上按過停止的執行中任務：做完目前這一步前 DB 還有紀錄，不要再列出來。"""

    async def render(self) -> "TasksPanel":
        self.clear_items()
        rows = [
            r
            for r in await self._lister(self._user_id, self._dm)
            if r.session_id not in self._stopping
        ]
        items: list[ui.Item[TasksPanel]] = [ui.TextDisplay(f"## 📋 你的任務（{len(rows)} 個）")]
        if self._notice:
            items.append(ui.TextDisplay(f"-# {self._notice}"))
        for n, row in enumerate(rows[:MAX_ROWS]):
            stop = ui.Button[TasksPanel](
                emoji=theme.STOP_EMOJI,
                label=theme.STOP_LABEL,
                style=discord.ButtonStyle.danger,
                custom_id=panel.encode(PANEL, "list", f"stop{n}"),
            )
            stop.callback = self._stopper_for(row)  # type: ignore[method-assign,assignment]
            items.append(ui.Section(ui.TextDisplay(_line(row)), accessory=stop))
        if len(rows) > MAX_ROWS:
            items.append(ui.TextDisplay(f"-# 還有 {len(rows) - MAX_ROWS} 個較早的任務沒有列出"))
        if not rows:
            items.append(ui.TextDisplay(EMPTY))
        items += await self._schedule_row()
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))
        return self

    async def _schedule_row(self) -> list[ui.Item[Any]]:
        """到「提醒與排程」頁的按鈕；功能關閉而且沒有任何任務時不顯示。"""
        manager, screen = self._scheduled, self._screen
        if manager is None or screen is None:
            return []
        count = len(await manager.listed(self._user_id))
        if not count and not await manager.enabled(self._user_id):
            return []
        button = ui.Button[TasksPanel](
            label=f"提醒與排程（{count}）",
            emoji="🗓",
            custom_id=panel.encode(PANEL, "list", "schedule"),
        )

        async def show(interaction: discord.Interaction) -> None:
            self._notice = None
            view = SchedulePanel(manager, screen, self._user_id, self._dm, self.render)
            await interaction.response.edit_message(view=await view.render())

        button.callback = show  # type: ignore[method-assign]
        return [ui.ActionRow(button)]

    def _stopper_for(self, row: TaskRow) -> Callback:
        async def stop(interaction: discord.Interaction) -> None:
            if await self._stopper(self._user_id, row.session_id):
                if row.status == RUNNING:
                    self._stopping.add(row.session_id)
                    self._notice = RUNNING_STOPPED
                else:
                    self._notice = STOPPED
            else:
                self._notice = ALREADY_ENDED
            await interaction.response.edit_message(view=await self.render())

        return stop


def make_panel_opener(
    lister: TaskLister,
    stopper: TaskStopper,
    scheduled: TaskManager | None = None,
    screen: Screen | None = None,
) -> PanelOpener:
    async def open_panel(interaction: discord.Interaction) -> None:
        dm = interaction.context.dm_channel
        view = TasksPanel(lister, stopper, interaction.user.id, dm, scheduled, screen)
        await interaction.response.send_message(view=await view.render(), ephemeral=True)

    return open_panel


def open_custom_id() -> str:
    return ids.encode(OPEN, PANEL)


def open_prompt() -> ui.LayoutView:
    """`&任務` 的回覆：按下去開啟按的人自己的清單（別人按到也只看到自己的）。"""
    button = ui.Button[ui.LayoutView](
        style=discord.ButtonStyle.primary,
        label=theme.OPEN_PRIVATE_LABEL,
        emoji=theme.OPEN_PRIVATE_EMOJI,
        custom_id=open_custom_id(),
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(ui.TextDisplay(OPEN_PROMPT), ui.ActionRow(button)))
    return view


_OPEN_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(OPEN))


def make_open_button(open_panel: PanelOpener) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class OpenTasksButton(ui.DynamicItem[ui.Button[Any]], template=_OPEN_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(
                ui.Button(
                    label=theme.OPEN_PRIVATE_LABEL,
                    emoji=theme.OPEN_PRIVATE_EMOJI,
                    custom_id=custom_id,
                )
            )
            parsed = ids.decode(custom_id)
            assert parsed is not None  # template 已保證格式正確
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "OpenTasksButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired or self.parsed.session_id != PANEL:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            await open_panel(interaction)

    return OpenTasksButton


def make_tasks_command(open_panel: PanelOpener) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("tasks", zh_TW="任務"), description="查看、停止你的任務，管理提醒與排程"
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def tasks(interaction: discord.Interaction) -> None:
        await open_panel(interaction)

    return tasks
