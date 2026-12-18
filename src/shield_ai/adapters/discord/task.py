"""bot 重啟後暫停的任務卡（07 §4.2，#255）。

重啟時還在執行中的 Session 改成暫停，卡片換成「⏸ bot 重新啟動，已暫停」與「▶ 繼續」「⏹ 停止」。
`custom_id` 是 `sa:1:task:{session_id}:{proceed|stop}`（#253）：沒有提問者 id，
handler 從 DB 讀 Session 判斷是不是本人。
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.adapters.discord.ui.cards.answer import plan_text
from shield_ai.agent.events import PlanItem

TASK = "task"
PROCEED = "proceed"
STOP = "stop"

PAUSED_NOTICE = "⏸ bot 重新啟動，已暫停。按「繼續」從中斷的地方接著做。"
TASK_ENDED = "這個任務已經結束或過期了。"
PROCEED_LABEL = "繼續"
PROCEED_EMOJI = "▶"

TaskHandler = Callable[[discord.Interaction, str, str], Awaitable[None]]
"""`(interaction, session_id, 動作)`；動作是 `PROCEED` 或 `STOP`。"""


def task_custom_id(session_id: str, action: str) -> str:
    return ids.encode(TASK, session_id, action)


def task_not_owner(owner_id: int) -> str:
    return f"只有提問的 <@{owner_id}> 可以操作。"


def render_paused(session_id: str, plan: tuple[PlanItem, ...]) -> ui.LayoutView:
    """暫停的卡片：計畫（審查過才會顯示，#84）＋狀態＋按鈕。

    之前的答案文字不顯示：有輸出審查時，審查通過才會顯示答案（#84 決定 A）。
    """
    items: list[ui.Item[ui.LayoutView]] = []
    if plan:
        items += [ui.TextDisplay(plan_text(plan)), ui.Separator()]
    items.append(ui.TextDisplay(PAUSED_NOTICE))
    proceed = ui.Button[ui.LayoutView](
        style=discord.ButtonStyle.primary,
        label=PROCEED_LABEL,
        emoji=PROCEED_EMOJI,
        custom_id=task_custom_id(session_id, PROCEED),
    )
    stop = ui.Button[ui.LayoutView](
        style=discord.ButtonStyle.secondary,
        label=theme.STOP_LABEL,
        emoji=theme.STOP_EMOJI,
        custom_id=task_custom_id(session_id, STOP),
    )
    items.append(ui.ActionRow(proceed, stop))
    view = ui.LayoutView(timeout=None)
    view.add_item(
        ui.Container(*items, accent_color=theme.STATE_STYLES[theme.TaskState.PAUSED].color)
    )
    return view


_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(TASK))


def make_task_button(handle: TaskHandler) -> type[ui.DynamicItem[ui.Button[Any]]]:
    """暫停卡片上「▶ 繼續」「⏹ 停止」的 handler；`handle` 由 app 層提供。"""

    class TaskButton(ui.DynamicItem[ui.Button[Any]], template=_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Button(label=PROCEED_LABEL, custom_id=custom_id))
            parsed = ids.decode(custom_id)
            assert parsed is not None  # template 已保證格式正確
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "TaskButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired or self.parsed.param not in (PROCEED, STOP):
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            await handle(interaction, self.parsed.session_id, self.parsed.param)

    return TaskButton
