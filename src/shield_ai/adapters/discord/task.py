"""任務卡的控制鈕 handler 與補充指示 Modal（07 §4，#255、#259）。

- 暫停的卡片：bot 重啟後還在執行中的、或使用者按了「⏸ 暫停」的（`render_paused`）。
- 按鈕 `sa:1:task:{session_id}:{proceed|stop|pause|instruct}`，handler 由 app 層提供。
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.adapters.discord.ui.cards.answer import AnswerState, render_answer
from shield_ai.adapters.discord.ui.cards.task_controls import (
    ACTIONS,
    INSTRUCT,
    PAUSE,
    PAUSED_NOTICE,
    PROCEED,
    STOP,
    TASK,
    task_custom_id,
)
from shield_ai.agent.events import PlanItem

__all__ = ["INSTRUCT", "PAUSE", "PAUSED_NOTICE", "PROCEED", "STOP", "task_custom_id"]

TASK_ENDED = "這個任務已經結束或過期了。"
INSTRUCTION_CHARS = 1000
"""補充指示的字數上限。"""

TaskHandler = Callable[[discord.Interaction, str, str], Awaitable[None]]
"""`(interaction, session_id, 動作)`；動作是 `ACTIONS` 之一。"""


def task_not_owner(owner_id: int) -> str:
    return f"只有提問的 <@{owner_id}> 可以操作。"


def render_paused(
    session_id: str,
    plan: tuple[PlanItem, ...],
    notice: str = PAUSED_NOTICE,
    assistant: str | None = None,
) -> ui.LayoutView:
    """暫停的卡片：計畫（審查過才會顯示，#84）＋說明＋「▶ 繼續」「⏹ 停止」。

    之前的答案文字不顯示：有輸出審查時，審查通過才會顯示答案（#84 決定 A）。
    """
    state = AnswerState(
        status=notice, plan=plan, task_id=session_id, paused=True, assistant=assistant
    )
    return render_answer(state, "")


class InstructModal(ui.Modal):
    """「💬 補充指示」：輸入後由 `submit(interaction, 指示)` 處理。"""

    def __init__(self, submit: Callable[[discord.Interaction, str], Awaitable[None]]) -> None:
        super().__init__(title="補充指示")
        self._submit = submit
        self.input = ui.TextInput[ui.Modal](
            style=discord.TextStyle.paragraph, max_length=INSTRUCTION_CHARS
        )
        self.add_item(
            ui.Label(
                text="要補充什麼？",
                description="做完目前這一步後，帶著這段指示繼續",
                component=self.input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._submit(interaction, self.input.value)


_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(TASK))


def make_task_button(handle: TaskHandler) -> type[ui.DynamicItem[ui.Button[Any]]]:
    """任務卡控制鈕的 handler；`handle` 由 app 層提供。"""

    class TaskButton(ui.DynamicItem[ui.Button[Any]], template=_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Button(label="任務", custom_id=custom_id))
            parsed = ids.decode(custom_id)
            assert parsed is not None  # template 已保證格式正確
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "TaskButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired or self.parsed.param not in ACTIONS:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            await handle(interaction, self.parsed.session_id, self.parsed.param)

    return TaskButton
