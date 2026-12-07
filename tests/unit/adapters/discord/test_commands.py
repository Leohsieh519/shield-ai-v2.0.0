"""Slash 指令：`/問`、`/新對話`（11 §1、§1.6、§3.4）。"""

from typing import Any
from unittest.mock import MagicMock

import discord
import pytest
from discord import app_commands

from shield_ai.adapters.discord.commands import (
    NEW_CHAT_REPLY,
    AskModal,
    ZhTwTranslator,
    ask_confirmation,
    make_ask_command,
    make_newchat_command,
)
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.modals: list[Any] = []

    async def send_message(self, content: str, *, ephemeral: bool = False, **_: Any) -> None:
        self.sent.append((content, ephemeral))

    async def send_modal(self, modal: Any) -> None:
        self.modals.append(modal)


class FakeUser(discord.User):
    def __init__(self) -> None:
        self.id = 7
        self.global_name = None
        self.name = "小明"


class FakeInteraction:
    def __init__(self, channel: Any, guild_id: int | None) -> None:
        self.channel = channel
        self.guild_id = guild_id
        self.user = FakeUser()
        self.response = FakeResponse()

    async def original_response(self) -> Any:
        return type("M", (), {"id": 555})()


async def _translated_payload(command: Any) -> dict[str, Any]:
    client = discord.Client(intents=discord.Intents.none())
    payload: dict[str, Any] = await command.get_translated_payload(
        app_commands.CommandTree(client), ZhTwTranslator()
    )
    await client.close()
    return payload


@pytest.mark.parametrize(
    ("channel", "guild_id", "scope"),
    [
        (type("C", (), {"id": 10})(), 1, Scope(channel_id=10, guild_id=1)),
        (MagicMock(spec=discord.Thread, id=30, parent_id=10), 1,
         Scope(channel_id=10, guild_id=1, thread_id=30)),
        (type("DM", (), {"id": 99})(), None, Scope(channel_id=99)),
    ],
)  # fmt: skip
async def test_newchat_resets_this_place_and_replies_ephemeral(
    channel: Any, guild_id: int | None, scope: Scope
) -> None:
    resets: list[tuple[int, Scope]] = []

    async def reset(user_id: int, scope: Scope) -> None:
        resets.append((user_id, scope))

    interaction = FakeInteraction(channel, guild_id)
    await make_newchat_command(reset).callback(interaction)  # type: ignore[arg-type]
    assert resets == [(7, scope)]
    assert interaction.response.sent == [(NEW_CHAT_REPLY, True)]


async def test_newchat_registered_as_english_with_zh_tw_name() -> None:
    async def reset(user_id: int, scope: Scope) -> None:
        pass

    payload = await _translated_payload(make_newchat_command(reset))
    assert payload["name"] == "newchat"
    assert payload["name_localizations"] == {"zh-TW": "新對話"}


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[InboundMessage, int | None]] = []

    async def __call__(self, inbound: InboundMessage, *, anchor: int | None = None) -> None:
        self.calls.append((inbound, anchor))


async def test_ask_confirms_publicly_then_hands_off_with_anchor() -> None:
    handle = Recorder()
    channel = MagicMock(spec=discord.Thread, id=30, parent_id=10)
    interaction = FakeInteraction(channel, 1)
    await make_ask_command(handle).callback(interaction, "明天台中\n會下雨嗎？")  # type: ignore[arg-type]
    assert interaction.response.sent == [(ask_confirmation("小明", "明天台中\n會下雨嗎？"), False)]
    ((inbound, anchor),) = handle.calls
    assert anchor == 555
    assert inbound.text == "明天台中\n會下雨嗎？"  # 內容原樣交給 Agent
    assert inbound.user == UserRef(7, "小明")
    assert inbound.scope == Scope(channel_id=10, guild_id=1, thread_id=30)
    assert inbound.command == "問"


@pytest.mark.parametrize("content", [None, "   "])
async def test_ask_without_content_opens_modal(content: str | None) -> None:
    handle = Recorder()
    interaction = FakeInteraction(type("DM", (), {"id": 99})(), None)
    await make_ask_command(handle).callback(interaction, content)  # type: ignore[arg-type]
    (modal,) = interaction.response.modals
    assert isinstance(modal, AskModal) and handle.calls == []

    code = "看這段\n```python\nprint(1)\n```"
    modal.content._value = code
    submit = FakeInteraction(type("DM", (), {"id": 99})(), None)
    await modal.on_submit(submit)  # type: ignore[arg-type]
    ((inbound, anchor),) = handle.calls
    assert inbound.text == code and anchor == 555  # 換行原樣保留
    assert inbound.scope == Scope(channel_id=99)
    assert submit.response.sent[0][1] is False


async def test_ask_registered_as_english_with_zh_tw_names() -> None:
    payload = await _translated_payload(make_ask_command(Recorder()))
    assert payload["name"] == "ask"
    assert payload["name_localizations"] == {"zh-TW": "問"}
    (option,) = payload["options"]
    assert option["name"] == "content"
    assert option["name_localizations"] == {"zh-TW": "內容"}
    assert option["required"] is False
    assert option["max_length"] == 6000


def test_confirmation_is_one_line_clipped_and_escaped() -> None:
    text = "# 標題\n" + "字" * 200
    confirmation = ask_confirmation("**小明**", text)
    first_line, subtext = confirmation.split("\n")
    assert first_line.startswith("💬 \\*\\*小明\\*\\* 問：\\# 標題 字")
    assert first_line.endswith("…")
    assert subtext == "-# 回答在下方 ↓"
    assert ask_confirmation("小明", "短問題") == "💬 小明 問：短問題\n-# 回答在下方 ↓"
