from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from shield_ai.adapters.discord.client import ShieldBot, ping
from shield_ai.agent.inbound import InboundMessage


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, content: str, **_: Any) -> None:
        self.sent.append(content)


class FakeInteraction:
    def __init__(self) -> None:
        self.response = FakeResponse()


async def test_ping_replies_pong() -> None:
    interaction = FakeInteraction()
    await ping.callback(interaction)  # type: ignore[arg-type]
    assert interaction.response.sent == ["pong"]


async def test_bot_memory_settings(tmp_path: Path) -> None:
    bot = ShieldBot(dev_guild_id=None, sync_state_path=tmp_path / "s")
    assert bot.intents.members is False
    assert bot.intents.message_content is True
    mentions = bot.allowed_mentions
    assert mentions is not None
    assert not (mentions.everyone or mentions.users or mentions.roles or mentions.replied_user)
    assert bot._connection.max_messages == 200
    await bot.close()


async def test_owner_ids(tmp_path: Path) -> None:
    # OWNER_IDS 有填時 /admin 的 is_owner() 依它判斷，不去問 Discord（#104）
    bot = ShieldBot(dev_guild_id=None, sync_state_path=tmp_path / "s", owner_ids=[7])
    assert await bot.is_owner(SimpleNamespace(id=7))  # type: ignore[arg-type]
    assert not await bot.is_owner(SimpleNamespace(id=8))  # type: ignore[arg-type]
    await bot.close()


class FakeMessage:
    def __init__(self, content: str) -> None:
        self.content = content
        self.id = 42
        self.guild = None
        self.attachments: list[Any] = []
        self.reference = None
        self.author = type("A", (), {"bot": False, "id": 1, "display_name": "u"})()
        self.channel = type("C", (), {"id": 2})()


async def test_on_message_forwards_inbound(tmp_path: Path) -> None:
    received: list[InboundMessage] = []

    anchors: list[int | None] = []

    async def handler(inbound: InboundMessage, *, anchor: int | None = None) -> None:
        received.append(inbound)
        anchors.append(anchor)

    bot = ShieldBot(dev_guild_id=None, sync_state_path=tmp_path / "s", on_inbound=handler)
    await bot.on_message(FakeMessage("你好"))  # type: ignore[arg-type]
    await bot.close()
    assert [(m.command, m.text) for m in received] == [("問", "你好")]
    assert anchors == [42]  # 回答卡回覆這則訊息（#113）


async def test_agent_commands_registered_only_with_handlers(tmp_path: Path) -> None:
    async def reset(user_id: int, scope: Any) -> None:
        pass

    async def handler(inbound: InboundMessage, *, anchor: int | None = None) -> None:
        pass

    async def stop(session_id: str) -> bool:
        return True

    ask = object()  # 註冊時不會呼叫
    cases: list[tuple[Any, Any, Any, Any, set[str], int]] = [
        (None, None, None, None, {"ping"}, 0),
        (handler, reset, stop, ask, {"ping", "ask", "newchat"}, 3),  # 停止鈕、提問按鈕、下拉選單
    ]
    for on_inbound, on_new_chat, on_stop, on_ask, expected, dynamic_items in cases:
        bot = ShieldBot(
            dev_guild_id=None,
            sync_state_path=tmp_path / "s",
            on_inbound=on_inbound,
            on_new_chat=on_new_chat,
            on_stop=on_stop,
            on_ask=on_ask,
        )
        bot.tree.sync = AsyncMock()  # type: ignore[method-assign]
        await bot.setup_hook()
        assert {c.name for c in bot.tree.get_commands()} == expected
        assert len(bot._connection._view_store._dynamic_items) == dynamic_items
        await bot.close()
        (tmp_path / "s").unlink()
