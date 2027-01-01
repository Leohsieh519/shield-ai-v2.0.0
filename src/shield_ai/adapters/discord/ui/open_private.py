"""前綴指令不能回 ephemeral：先回一顆「🔒 開啟（只有你看得到）」，按的人開自己的面板（07 §10）。"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme

PanelOpener = Callable[[discord.Interaction], Awaitable[None]]


def open_prompt(custom_id: str, text: str) -> ui.LayoutView:
    """別人按到也只看到自己的面板。"""
    button = ui.Button[ui.LayoutView](
        style=discord.ButtonStyle.primary,
        label=theme.OPEN_PRIVATE_LABEL,
        emoji=theme.OPEN_PRIVATE_EMOJI,
        custom_id=custom_id,
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(ui.TextDisplay(text), ui.ActionRow(button)))
    return view


def make_open_button(
    action: str, panel: str, open_panel: PanelOpener
) -> type[ui.DynamicItem[ui.Button[Any]]]:
    """`action`、`panel` 是按鈕 `custom_id` 的動作與面板名稱；發出去的按鈕還在頻道裡，不要改。"""
    template = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(action))

    class OpenButton(ui.DynamicItem[ui.Button[Any]], template=template):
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
        ) -> "OpenButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired or self.parsed.session_id != panel:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            await open_panel(interaction)

    return OpenButton
