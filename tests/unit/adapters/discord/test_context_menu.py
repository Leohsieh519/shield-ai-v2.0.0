"""右鍵選單：摘要、翻譯、交給 Agent 處理（07 §10、#290）。不打真實 Discord API。"""

from types import SimpleNamespace
from typing import Any

import discord
from discord import app_commands

from shield_ai.adapters.discord.commands import ASK_CONFIRMATION, ZhTwTranslator
from shield_ai.adapters.discord.context_menu import (
    EMPTY,
    REFUSED,
    SUMMARIZE,
    DelegateModal,
    make_context_menus,
    translate_prompt,
)
from shield_ai.adapters.discord.interaction_sink import InteractionSink
from shield_ai.adapters.discord.quote import REFUSED_QUOTE, Quote
from shield_ai.agent.inbound import InboundMessage, Scope


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.modals: list[Any] = []
        self.deferred: dict[str, Any] | None = None

    async def defer(self, **kwargs: Any) -> None:
        self.deferred = kwargs

    async def send_message(self, content: str, *, ephemeral: bool = False, **_: Any) -> None:
        self.sent.append((content, ephemeral))

    async def send_modal(self, modal: Any) -> None:
        self.modals.append(modal)


class FakeInteraction:
    """在 bot 能發言的伺服器頻道按右鍵。"""

    def __init__(self) -> None:
        self.channel = SimpleNamespace(id=10)
        self.guild_id = 1
        self.user = SimpleNamespace(id=7, display_name="小明")
        self.locale = discord.Locale.taiwan_chinese
        self.response = FakeResponse()
        self.context = app_commands.AppCommandContext(guild=True, dm_channel=False)
        self.app_permissions = discord.Permissions(send_messages=True)

    def is_guild_integration(self) -> bool:
        return True

    async def original_response(self) -> Any:
        return SimpleNamespace(id=555)


async def _translated_payload(command: Any) -> dict[str, Any]:
    client = discord.Client(intents=discord.Intents.none())
    payload: dict[str, Any] = await command.get_translated_payload(
        app_commands.CommandTree(client), ZhTwTranslator()
    )
    await client.close()
    return payload


class Handle:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, inbound: InboundMessage, **kwargs: Any) -> None:
        self.calls.append({"inbound": inbound, **kwargs})

    async def refusal(self, inbound: InboundMessage) -> str | None:
        return None


def message(content: str = "他說的話", attachments: tuple[Any, ...] = ()) -> Any:
    return SimpleNamespace(
        author=SimpleNamespace(id=42, display_name="sangege"),
        content=content,
        embeds=[],
        attachments=list(attachments),
        message_snapshots=[],
        components=[],
        stickers=[],
        poll=None,
    )


def menus(handle: Handle, *, refused: bool = False, language: str = "English") -> list[Any]:
    async def refuses(quote: Quote, asker_id: int) -> bool:
        return refused

    async def language_of(user_id: int, locale: discord.Locale) -> str:
        return language

    return make_context_menus(handle, refuses, language_of)


async def test_registered_with_english_names_and_zh_tw() -> None:
    payloads = [await _translated_payload(m) for m in menus(Handle())]
    assert [(p["name"], p["name_localizations"]) for p in payloads] == [
        ("Summarize with Shield AI", {"zh-TW": "用 Shield AI 摘要"}),
        ("Translate", {"zh-TW": "翻譯"}),
        ("Send to Agent", {"zh-TW": "交給 Agent 處理"}),
    ]
    for p in payloads:
        assert p["type"] == 3  # Message Context Menu
        assert p["integration_types"] == [0, 1]
        assert p["contexts"] == [0, 1, 2]


async def test_summarize_posts_public_card_and_quotes_the_message() -> None:
    handle = Handle()
    interaction = FakeInteraction()
    summarize = menus(handle)[0]
    await summarize.callback(interaction, message())
    assert interaction.response.sent == [(ASK_CONFIRMATION, False)]  # 和 `/問` 一樣公開（#610）
    (call,) = handle.calls
    assert call["inbound"].text == SUMMARIZE
    assert call["inbound"].scope == Scope(channel_id=10, guild_id=1)
    assert call["anchor"] == 555
    assert call["quote"].text == "他說的話" and call["quote"].author_id == 42


async def test_public_where_the_bot_cannot_post() -> None:
    """bot 不能自己發訊息的地方：卡片寫在 interaction 的回覆上，也是公開的。"""
    handle = Handle()
    interaction = FakeInteraction()
    interaction.app_permissions = discord.Permissions.none()
    await menus(handle)[1].callback(interaction, message())
    assert interaction.response.deferred == {"thinking": True}
    assert isinstance(handle.calls[0]["sink"], InteractionSink)


async def test_translate_uses_users_language() -> None:
    handle = Handle()
    await menus(handle, language="日本語")[1].callback(FakeInteraction(), message())
    assert handle.calls[0]["inbound"].text == translate_prompt("日本語")


async def test_refused_quote_is_not_summarized() -> None:
    handle = Handle()
    interaction = FakeInteraction()
    await menus(handle, refused=True)[0].callback(interaction, message())
    assert interaction.response.sent == [(REFUSED, True)]
    assert handle.calls == []


async def test_empty_message_is_not_sent_to_model() -> None:
    handle = Handle()
    interaction = FakeInteraction()
    await menus(handle)[1].callback(interaction, message(""))
    assert interaction.response.sent == [(EMPTY, True)]
    assert handle.calls == []


async def test_delegate_opens_modal_then_posts_public_card() -> None:
    handle = Handle()
    interaction = FakeInteraction()
    await menus(handle)[2].callback(interaction, message())
    (modal,) = interaction.response.modals
    assert isinstance(modal, DelegateModal)
    modal.content._value = "幫我查證這段說法"
    submit = FakeInteraction()
    await modal.on_submit(submit)  # type: ignore[arg-type]
    assert submit.response.sent == [(ASK_CONFIRMATION, False)]  # 和 `/問` 一樣公開
    (call,) = handle.calls
    assert call["inbound"].text == "幫我查證這段說法"
    assert call["anchor"] == 555 and call["quote"].text == "他說的話"


async def test_delegate_refused_still_runs_without_quote() -> None:
    handle = Handle()
    interaction = FakeInteraction()
    await menus(handle, refused=True)[2].callback(interaction, message())
    (modal,) = interaction.response.modals
    modal.content._value = "幫我回覆"
    await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
    assert handle.calls[0]["quote"] is REFUSED_QUOTE
