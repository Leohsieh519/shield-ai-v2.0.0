"""核准區塊的按鈕 handler（docs/07-interaction-ui.md §7、§8，#269）。

按鈕 `sa:1:approve:{session_id}:{once|session|deny}`；誰可以按、等待的是哪個工具呼叫，
由 app 層從 DB 的等待狀態讀（伺服器端檢查），bot 重啟後舊卡片照樣能按。
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.adapters.discord.ui.cards.approval import APPROVE, DECISIONS
from shield_ai.agent.protocol import Decision

APPROVAL_ENDED = "這個核准已經結束或過期了。"
APPROVAL_BUSY = "已經收到決定，正在處理。"

ApproveHandler = Callable[[discord.Interaction, str, Decision], Awaitable[None]]
"""`(interaction, session_id, 決定)`。"""


def approval_not_owner(owner_id: int) -> str:
    return f"只有提問的 <@{owner_id}> 可以決定。"


_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(APPROVE))


def make_approve_button(handle: ApproveHandler) -> type[ui.DynamicItem[ui.Button[Any]]]:
    """核准區塊三顆按鈕的 handler；`handle` 由 app 層提供。"""

    class ApproveButton(ui.DynamicItem[ui.Button[Any]], template=_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Button(label="核准", custom_id=custom_id))
            parsed = ids.decode(custom_id)
            assert parsed is not None  # template 已保證格式正確
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "ApproveButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired or self.parsed.param not in DECISIONS:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            await handle(interaction, self.parsed.session_id, self.parsed.param)

    return ApproveButton
