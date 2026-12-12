"""Directory 測試：只查得到提問者自己也看得到的（#215）。"""

from types import SimpleNamespace as NS
from typing import Any

import discord

from shield_ai.adapters.discord.directory import Directory
from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.tools.base import ToolContext

ASKER, FRIEND, STRANGER = 1, 2, 9
HERE, ELSEWHERE = 10, 11
OPEN, HIDDEN, PRIVATE_THREAD, FOREIGN = 20, 21, 22, 23


def _ctx(guild_id: int | None = HERE, user_id: int = ASKER) -> ToolContext:
    return ToolContext("s1", UserRef(id=user_id, display_name="u"), Scope(OPEN, guild_id))


def _not_found() -> discord.NotFound:
    return discord.NotFound(NS(status=404, reason="Not Found"), "unknown")  # type: ignore[arg-type]


class FakeGuild:
    def __init__(self, id: int, members: dict[int, Any], channels: dict[int, Any]) -> None:
        self.id, self.name, self.member_count = id, f"伺服器{id}", 42
        self._members, self._channels = members, channels

    def get_member(self, user_id: int) -> None:
        return None  # 沒有 members intent

    async def fetch_member(self, user_id: int) -> Any:
        if user_id not in self._members:
            raise _not_found()
        return self._members[user_id]

    def get_channel_or_thread(self, channel_id: int) -> Any:
        return self._channels.get(channel_id)


def _channel(
    id: int, *, visible: bool, type: discord.ChannelType = discord.ChannelType.text
) -> Any:
    return NS(id=id, name=f"c{id}", type=type, permissions_for=lambda m: NS(view_channel=visible))


def _directory() -> Directory:
    here = FakeGuild(
        HERE,
        {
            ASKER: NS(id=ASKER, name="asker", display_name="提問者"),
            FRIEND: NS(id=FRIEND, name="friend", display_name="伺服器暱稱"),
        },
        {
            OPEN: _channel(OPEN, visible=True),
            HIDDEN: _channel(HIDDEN, visible=False),
            PRIVATE_THREAD: _channel(
                PRIVATE_THREAD, visible=True, type=discord.ChannelType.private_thread
            ),
        },
    )
    elsewhere = FakeGuild(ELSEWHERE, {}, {FOREIGN: _channel(FOREIGN, visible=True)})
    users = {
        FRIEND: NS(id=FRIEND, name="friend", display_name="全域名稱"),
        STRANGER: NS(id=STRANGER, name="stranger", display_name="陌生人"),
    }

    async def fetch_user(user_id: int) -> Any:
        if user_id not in users:
            raise _not_found()
        return users[user_id]

    directory = Directory()
    directory.client = NS(  # type: ignore[assignment]
        get_guild={HERE: here, ELSEWHERE: elsewhere}.get, fetch_user=fetch_user
    )
    return directory


async def test_user() -> None:
    d = _directory()
    assert await d.lookup("user", FRIEND, _ctx()) == (
        "使用者：friend（顯示名稱：伺服器暱稱），ID：2"
    )
    # 不在這個伺服器、或在私訊裡：只有 Discord 公開的名稱
    assert "陌生人" in (await d.lookup("user", STRANGER, _ctx()) or "")
    assert "全域名稱" in (await d.lookup("user", FRIEND, _ctx(None)) or "")
    assert await d.lookup("user", 404, _ctx()) is None


async def test_only_the_current_guild() -> None:
    d = _directory()
    assert await d.lookup("guild", HERE, _ctx()) == "伺服器：伺服器10，ID：10，成員：42 人"
    assert await d.lookup("guild", ELSEWHERE, _ctx()) is None
    assert await d.lookup("guild", HERE, _ctx(None)) is None


async def test_only_channels_the_asker_can_see() -> None:
    d = _directory()
    assert await d.lookup("channel", OPEN, _ctx()) == "頻道：c20，ID：20，類型：text"
    for hidden in (HIDDEN, PRIVATE_THREAD, FOREIGN, 404):
        assert await d.lookup("channel", hidden, _ctx()) is None
    # 提問者不是這個伺服器的成員：查不到權限就不給看
    assert await d.lookup("channel", OPEN, _ctx(user_id=STRANGER)) is None


async def test_before_the_bot_exists() -> None:
    assert await Directory().lookup("user", FRIEND, _ctx()) is None
