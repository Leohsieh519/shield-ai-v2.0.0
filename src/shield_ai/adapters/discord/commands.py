"""Slash 指令：`/新對話`，以及指令名稱的 `zh-TW` 在地化（11 §1、§1.6）。

Slash 指令以英文名稱註冊，`locale_str` 的 `zh_TW` 參數是繁中介面顯示的名稱。
"""

from collections.abc import Awaitable, Callable
from typing import Any

import discord
from discord import app_commands
from discord.app_commands import locale_str

from shield_ai.adapters.discord.inbound import scope_of
from shield_ai.agent.inbound import Scope

NewChatHandler = Callable[[int, Scope], Awaitable[None]]
"""`(user_id, scope)` → 結束這位使用者在這個地方的對話（`ConversationMemory.reset`）。"""

NEW_CHAT_REPLY = "🆕 已開始新對話，下一次提問不會帶入之前的內容。"


class ZhTwTranslator(app_commands.Translator):
    """把 `locale_str(..., zh_TW="…")` 的繁中名稱送給 Discord。"""

    async def translate(
        self,
        string: locale_str,
        locale: discord.Locale,
        context: app_commands.TranslationContextTypes,
    ) -> str | None:
        if locale is discord.Locale.taiwan_chinese:
            zh_tw: str | None = string.extras.get("zh_TW")
            return zh_tw
        return None


def make_newchat_command(reset: NewChatHandler) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("newchat", zh_TW="新對話"), description="清空目前的對話，從頭開始"
    )
    async def newchat(interaction: discord.Interaction) -> None:
        # Slash 指令一定在某個頻道或私訊裡執行
        assert interaction.channel is not None
        await reset(interaction.user.id, scope_of(interaction.channel, interaction.guild_id))
        await interaction.response.send_message(NEW_CHAT_REPLY, ephemeral=True)

    return newchat
