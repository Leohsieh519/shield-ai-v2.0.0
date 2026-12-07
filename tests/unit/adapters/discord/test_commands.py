"""`/新對話`：結束下指令的人在這個地方的對話、ephemeral 確認、zh-TW 名稱（11 §1、§1.6）。"""

from typing import Any
from unittest.mock import MagicMock

import discord
import pytest
from discord import app_commands

from shield_ai.adapters.discord.commands import (
    NEW_CHAT_REPLY,
    ZhTwTranslator,
    make_newchat_command,
)
from shield_ai.agent.inbound import Scope


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []

    async def send_message(self, content: str, *, ephemeral: bool = False, **_: Any) -> None:
        self.sent.append((content, ephemeral))


class FakeInteraction:
    def __init__(self, channel: Any, guild_id: int | None) -> None:
        self.channel = channel
        self.guild_id = guild_id
        self.user = type("U", (), {"id": 7})()
        self.response = FakeResponse()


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

    client = discord.Client(intents=discord.Intents.none())
    tree = app_commands.CommandTree(client)
    command = make_newchat_command(reset)
    payload = await command.get_translated_payload(tree, ZhTwTranslator())
    await client.close()
    assert payload["name"] == "newchat"
    assert payload["name_localizations"] == {"zh-TW": "新對話"}
