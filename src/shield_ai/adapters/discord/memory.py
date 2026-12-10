"""記憶的 Discord 元件：回答卡「🧠 已記住」旁的「↩️ 復原」（10 §4.1、#137）。

用 `DynamicItem` 依 `custom_id` 樣式比對註冊，bot 重啟後舊卡片上的按鈕也能按（07 §8）。
`custom_id` 的 session 欄位放提問者、參數放記憶編號，只有提問者本人能復原。
"""

import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme

UNDO = "undo"

UndoHandler = Callable[[int, Sequence[int]], Awaitable[int]]
"""`(user_id, 記憶編號)` → 刪掉本人的這些記憶（`MemoryStore.undo`），回傳實際復原的條數。"""

UNDONE = "↩️ 已復原，不會記住這件事。"
ALREADY_UNDONE = "已經復原過了。"


def undo_custom_id(owner_id: int, memory_ids: Sequence[int]) -> str:
    """放不下的編號（超過 `custom_id` 長度上限）不放：一回合記住那麼多件事的情況很少見。"""
    room = ids.MAX_LENGTH - len(ids.encode(UNDO, str(owner_id)))
    param = ""
    for memory_id in memory_ids:
        longer = f"{param}-{memory_id}" if param else str(memory_id)
        if len(longer) > room:
            break
        param = longer
    return ids.encode(UNDO, str(owner_id), param)


def undo_not_owner(owner_id: int) -> str:
    return f"只有提問的 <@{owner_id}> 可以復原。"


_UNDO_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(UNDO))


def make_undo_button(undo: UndoHandler) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class UndoButton(ui.DynamicItem[ui.Button[Any]], template=_UNDO_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(
                ui.Button(label=theme.UNDO_LABEL, emoji=theme.UNDO_EMOJI, custom_id=custom_id)
            )
            parsed = ids.decode(custom_id)
            # template 已保證格式正確
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "UndoButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            owner_id = int(self.parsed.session_id)
            if interaction.user.id != owner_id:
                await interaction.response.send_message(undo_not_owner(owner_id), ephemeral=True)
                return
            memory_ids = [int(i) for i in self.parsed.param.split("-") if i]
            done = await undo(owner_id, memory_ids)
            await interaction.response.send_message(
                UNDONE if done else ALREADY_UNDONE, ephemeral=True
            )

    return UndoButton
