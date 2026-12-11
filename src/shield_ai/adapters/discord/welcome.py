"""引導區塊的「👌 知道了」：只有提問者本人能把區塊從卡片上收起來（11 §3.1，#134）。

用 `DynamicItem` 依 `custom_id` 樣式比對，bot 重啟後舊卡片上的按鈕也能按（07 §8）。
"""

import re
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.adapters.discord.ui.cards.welcome import (
    DISMISS,
    DISMISS_EMOJI,
    DISMISS_LABEL,
    WELCOME_ID,
)


def not_owner(owner_id: int) -> str:
    return f"只有提問的 <@{owner_id}> 可以收起來。"


def without_welcome(message: discord.Message) -> ui.LayoutView:
    """卡片拿掉引導區塊後的樣子；其他元件（答案、按鈕、圖片）原樣保留。"""
    view = ui.LayoutView.from_message(message, timeout=None)
    for item in list(view.children):
        if item.id == WELCOME_ID:
            view.remove_item(item)
    return view


_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(DISMISS))


class DismissButton(ui.DynamicItem[ui.Button[Any]], template=_TEMPLATE):
    def __init__(self, custom_id: str) -> None:
        super().__init__(ui.Button(label=DISMISS_LABEL, emoji=DISMISS_EMOJI, custom_id=custom_id))
        parsed = ids.decode(custom_id)
        # template 已保證格式正確
        assert parsed is not None
        self.parsed = parsed

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
    ) -> "DismissButton":
        return cls(match.string)

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.parsed.expired:
            await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
            return
        owner_id = int(self.parsed.session_id)
        if interaction.user.id != owner_id or interaction.message is None:
            await interaction.response.send_message(not_owner(owner_id), ephemeral=True)
            return
        await interaction.response.edit_message(view=without_welcome(interaction.message))
