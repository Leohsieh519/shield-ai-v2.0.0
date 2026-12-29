"""卡片按鈕的 handler（docs/07-interaction-ui.md §8）。

用 `DynamicItem` 依 `custom_id` 樣式比對註冊：handler 只靠 `custom_id` 裡的資料判斷，
bot 重啟後舊卡片上的按鈕按下去也會有回應。
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.adapters.discord.ui.cards.answer import render_sources
from shield_ai.adapters.discord.ui.cards.queue import SWITCH

STOP = "stop"

StopHandler = Callable[[str], Awaitable[bool]]
"""`session_id` → 停止這次回答；回答已經結束（或 bot 重啟過）時回傳 False。"""

SwitchHandler = Callable[[str, str], Awaitable[bool]]
"""`(session_id, 模型)` → 排隊中的回答改用這個模型；已經輪到時回傳 False（#617）。"""

SWITCH_TOO_LATE = "已經輪到這個回答了，這次不能換模型。"
STOP_FINISHED = "這個回答已經結束了。"


def stop_custom_id(session_id: str, owner_id: int) -> str:
    """停止按鈕的 `custom_id`：參數放提問者的 user id，只有他能按。"""
    return ids.encode(STOP, session_id, str(owner_id))


def stop_not_owner(owner_id: int) -> str:
    return f"只有提問的 <@{owner_id}> 可以停止。"


_STOP_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(STOP))


def make_stop_button(stop: StopHandler) -> type[ui.DynamicItem[ui.Button[Any]]]:
    """回答卡「⏹ 停止」的 handler；`stop` 由 app 層提供（呼叫 `Agent.cancel`）。"""

    class StopButton(ui.DynamicItem[ui.Button[Any]], template=_STOP_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(
                ui.Button(label=theme.STOP_LABEL, emoji=theme.STOP_EMOJI, custom_id=custom_id)
            )
            parsed = ids.decode(custom_id)
            # template 已保證格式正確
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "StopButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            owner_id = int(self.parsed.param)
            if interaction.user.id != owner_id:
                await interaction.response.send_message(stop_not_owner(owner_id), ephemeral=True)
                return
            if not await stop(self.parsed.session_id):
                await interaction.response.send_message(STOP_FINISHED, ephemeral=True)
                return
            # 卡片會自己更新成「已停止」，這裡只要確認收到
            await interaction.response.defer()

    return StopButton


_SWITCH_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(SWITCH))


def make_switch_select(switch: SwitchHandler) -> type[ui.DynamicItem[ui.Select[Any]]]:
    """排隊中「換一家的模型」選單的 handler（呼叫 `Agent.switch_model`）。"""

    class SwitchSelect(ui.DynamicItem[ui.Select[Any]], template=_SWITCH_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Select(custom_id=custom_id))
            parsed = ids.decode(custom_id)
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "SwitchSelect":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            owner_id = int(self.parsed.param)
            if interaction.user.id != owner_id:
                text = f"只有提問的 <@{owner_id}> 可以換模型。"
                await interaction.response.send_message(text, ephemeral=True)
                return
            data: Any = interaction.data or {}
            picked = str(next(iter(data.get("values", [])), ""))
            if not await switch(self.parsed.session_id, picked):
                await interaction.response.send_message(SWITCH_TOO_LATE, ephemeral=True)
                return
            # 卡片會自己更新，這裡只要確認收到
            await interaction.response.defer()

    return SwitchSelect


SOURCES = "sources"
SourcesLookup = Callable[[str], Awaitable[tuple[str, ...]]]
"""session_id → 那次回答的全部來源（`SourceRepo.get`）；過期或刪掉了是空的。"""
SOURCES_GONE = "這則回答的來源已經過了保存期限，或已被刪除。"
_SOURCES_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(SOURCES))


def sources_custom_id(session_id: str) -> str:
    return ids.encode(SOURCES, session_id)


def make_sources_button(lookup: SourcesLookup) -> type[ui.DynamicItem[ui.Button[Any]]]:
    """回答卡「🔗 全部來源」：看得到卡片的人都可以按，bot 重啟後也有效（#660）。"""

    class SourcesButton(ui.DynamicItem[ui.Button[Any]], template=_SOURCES_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(
                ui.Button(label=theme.SOURCES_LABEL, emoji=theme.SOURCES_EMOJI, custom_id=custom_id)
            )
            parsed = ids.decode(custom_id)
            # template 已保證格式正確
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "SourcesButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            urls = await lookup(self.parsed.session_id)
            if not urls:
                await interaction.response.send_message(SOURCES_GONE, ephemeral=True)
                return
            first, *rest = render_sources(urls)
            await interaction.response.send_message(view=first, ephemeral=True)
            for view in rest:
                await interaction.followup.send(view=view, ephemeral=True)

    return SourcesButton
