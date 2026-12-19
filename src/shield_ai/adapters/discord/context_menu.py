"""右鍵選單（Message Context Menu）：用 Shield AI 摘要、翻譯、交給 Agent 處理（07 §10、#290）。

- 被點的訊息照引用的規則帶入（11 §2.3、`quote.py`）：包成不可信內容、附件一起帶入、
  只帶那一則、對方在 `/設定` 拒絕被引用時不帶入。右鍵的訊息是 interaction 送來的，
  附件網址是當下簽的，不用再 `fetch_message`（使用者安裝的 App 在 bot 不在的地方也抓不到）。
- 「摘要」「翻譯」用固定的問題送進同一個 Agent 主迴圈，**只給自己看**（ephemeral）：
  是自己讀別人訊息用的，公開貼出來會像在對方訊息下面代讀（#290 第 3 點）。
- 「交給 Agent 處理」先開 Modal 輸入要做什麼，和 `/問` 一樣是公開的卡片。
- 權限、配額、黑名單、輸入與輸出審查都在 `InboundHandler` 裡，和 `/問` 相同。
"""

from collections.abc import Awaitable, Callable
from typing import Any

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.commands import ASK_MODAL_MAX, InboundHandler, _ask, _scope
from shield_ai.adapters.discord.inbound import user_ref
from shield_ai.adapters.discord.interaction_sink import InteractionSink
from shield_ai.adapters.discord.quote import REFUSED_QUOTE, Quote, quote_of
from shield_ai.agent.inbound import InboundMessage

Refuses = Callable[[Quote, int], Awaitable[bool]]
"""`(引用, 提問者 id)` → 被引用的人是否拒絕被引用（`/設定` →「隱私」）。"""
LanguageOf = Callable[[int, discord.Locale], Awaitable[str]]
"""`(使用者 id, Discord 介面語言)` → 翻譯的目標語言名稱（`/設定` 的語言優先）。"""

SUMMARIZE = "請摘要這則訊息的重點。"
EMPTY = "這則訊息沒有可以處理的文字或附件。"
REFUSED = "對方設定為不提供引用，沒辦法處理這則訊息。"


def translate_prompt(language: str) -> str:
    return f"請把這則訊息翻譯成{language}，只給譯文。"


def _usable(quote: Quote) -> bool:
    return bool(quote.text.strip() or quote.attachments)


def _inbound(interaction: discord.Interaction, text: str) -> InboundMessage:
    return InboundMessage(
        platform="discord", user=user_ref(interaction.user), scope=_scope(interaction), text=text
    )


async def _private(
    handle: InboundHandler,
    refuses: Refuses,
    interaction: discord.Interaction,
    message: discord.Message,
    prompt: Callable[[], Awaitable[str]],
) -> None:
    """摘要、翻譯：拒絕被引用或沒有內容時直接說明，不呼叫模型。"""
    quote = quote_of(message)
    if await refuses(quote, interaction.user.id):
        await interaction.response.send_message(REFUSED, ephemeral=True)
        return
    if not _usable(quote):
        await interaction.response.send_message(EMPTY, ephemeral=True)
        return
    text = await prompt()
    await interaction.response.defer(thinking=True, ephemeral=True)
    sink = InteractionSink(interaction, ephemeral=True)
    await handle(_inbound(interaction, text), sink=sink, quote=quote)


class DelegateModal(ui.Modal, title="交給 Agent 處理"):
    content: ui.TextInput["DelegateModal"] = ui.TextInput(
        label="要做什麼",
        placeholder="例如：幫我回覆這則、查證這段說法",
        style=discord.TextStyle.paragraph,
        max_length=ASK_MODAL_MAX,
    )

    def __init__(self, handle: InboundHandler, quote: Quote) -> None:
        super().__init__()
        self._handle = handle
        self._quote = quote

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ask(self._handle, interaction, self.content.value, quote=self._quote)


def _contexts(command: app_commands.ContextMenu) -> app_commands.ContextMenu:
    # 和 `/問` 一樣：使用者安裝的 App 在 bot 不在的伺服器、私訊也能用（D6）
    command = app_commands.allowed_installs(guilds=True, users=True)(command)
    return app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)(command)


def make_context_menus(
    handle: InboundHandler, refuses: Refuses, language_of: LanguageOf
) -> list[app_commands.ContextMenu]:
    async def summarize(interaction: discord.Interaction, message: discord.Message) -> None:
        async def prompt() -> str:
            return SUMMARIZE

        await _private(handle, refuses, interaction, message, prompt)

    async def translate(interaction: discord.Interaction, message: discord.Message) -> None:
        async def prompt() -> str:
            return translate_prompt(await language_of(interaction.user.id, interaction.locale))

        await _private(handle, refuses, interaction, message, prompt)

    async def delegate(interaction: discord.Interaction, message: discord.Message) -> None:
        quote = quote_of(message)
        # 拒絕被引用時照樣可以交辦，只是不帶入那則訊息（和回覆別人的訊息一樣，11 §2.3）
        if await refuses(quote, interaction.user.id):
            quote = REFUSED_QUOTE
        elif not _usable(quote):
            await interaction.response.send_message(EMPTY, ephemeral=True)
            return
        await interaction.response.send_modal(DelegateModal(handle, quote))

    menus: list[tuple[str, str, Any]] = [
        ("Summarize with Shield AI", "用 Shield AI 摘要", summarize),
        ("Translate", "翻譯", translate),
        ("Send to Agent", "交給 Agent 處理", delegate),
    ]
    return [
        _contexts(app_commands.ContextMenu(name=locale_str(name, zh_TW=zh_tw), callback=callback))
        for name, zh_tw, callback in menus
    ]
