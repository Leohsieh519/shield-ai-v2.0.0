"""Slash 指令：`/問`、`/新對話`，以及指令名稱的 `zh-TW` 在地化（11 §1、§1.6、§3.4）。

Slash 指令以英文名稱註冊，`locale_str` 的 `zh_TW` 參數是繁中介面顯示的名稱。
"""

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.inbound import scope_of, user_ref
from shield_ai.agent.inbound import InboundMessage, Scope


class InboundHandler(Protocol):
    """處理一則 `InboundMessage`。`anchor` 是回答卡要回覆的訊息 id（`/問` 的確認訊息）。"""

    def __call__(
        self, inbound: InboundMessage, *, anchor: int | None = None
    ) -> Awaitable[None]: ...


NewChatHandler = Callable[[int, Scope], Awaitable[None]]
"""`(user_id, scope)` → 結束這位使用者在這個地方的對話（`ConversationMemory.reset`）。"""

NEW_CHAT_REPLY = "🆕 已開始新對話，下一次提問不會帶入之前的內容。"

ASK_OPTION_MAX = 6000
"""Slash 字串參數的上限（Discord 規定）。"""
ASK_MODAL_MAX = 4000
"""Modal 多行輸入框的上限（Discord 規定）。"""
PREVIEW_CHARS = 100
"""確認訊息顯示的問題字數（11 §3.4）。"""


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


def _scope(interaction: discord.Interaction) -> Scope:
    # Slash 指令一定在某個頻道或私訊裡執行
    assert interaction.channel is not None
    return scope_of(interaction.channel, interaction.guild_id)


def make_newchat_command(reset: NewChatHandler) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("newchat", zh_TW="新對話"), description="清空目前的對話，從頭開始"
    )
    async def newchat(interaction: discord.Interaction) -> None:
        await reset(interaction.user.id, _scope(interaction))
        await interaction.response.send_message(NEW_CHAT_REPLY, ephemeral=True)

    return newchat


def ask_confirmation(display_name: str, text: str) -> str:
    """`/問` 的公開確認訊息：讓頻道裡的人知道卡片在回答什麼（11 §3.4）。

    問題壓成一行、只取前 100 字，並跳脫 Markdown，避免程式碼區塊或標題把訊息版面弄亂。
    """
    preview = " ".join(text.split())
    if len(preview) > PREVIEW_CHARS:
        preview = preview[: PREVIEW_CHARS - 1] + "…"
    name = discord.utils.escape_markdown(display_name)
    return f"💬 {name} 問：{discord.utils.escape_markdown(preview)}\n-# 回答在下方 ↓"


async def _ask(handle: InboundHandler, interaction: discord.Interaction, text: str) -> None:
    # 先回 interaction（3 秒內），卡片由 bot 自己發，之後的更新沒有 15 分鐘限制（D13）
    await interaction.response.send_message(ask_confirmation(interaction.user.display_name, text))
    confirmation = await interaction.original_response()
    inbound = InboundMessage(
        platform="discord", user=user_ref(interaction.user), scope=_scope(interaction), text=text
    )
    await handle(inbound, anchor=confirmation.id)


class AskModal(ui.Modal, title="問"):
    """`/問` 沒填內容時開的多行輸入框（Slash 參數不能換行，11 §1.5）。"""

    content: ui.TextInput["AskModal"] = ui.TextInput(
        label="內容", style=discord.TextStyle.paragraph, max_length=ASK_MODAL_MAX
    )

    def __init__(self, handle: InboundHandler) -> None:
        super().__init__()
        self._handle = handle

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ask(self._handle, interaction, self.content.value)


def make_ask_command(handle: InboundHandler) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("ask", zh_TW="問"), description="向輝盾 AI 提問或交辦事情"
    )
    @app_commands.rename(content=locale_str("content", zh_TW="內容"))
    @app_commands.describe(content="想問的內容；不填會開一個可以換行的輸入框")
    async def ask(
        interaction: discord.Interaction,
        content: app_commands.Range[str, 1, ASK_OPTION_MAX] | None = None,
    ) -> None:
        if content is None or not content.strip():
            await interaction.response.send_modal(AskModal(handle))
            return
        await _ask(handle, interaction, content)

    return ask
