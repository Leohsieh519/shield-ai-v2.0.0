from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from discord.components import _component_factory

from shield_ai.adapters.discord.branch import follow_custom_id
from shield_ai.adapters.discord.client import ShieldBot, ping
from shield_ai.adapters.discord.quote import REFUSED
from shield_ai.adapters.discord.ui.cards.answer import AnswerState, render_answer
from shield_ai.agent.inbound import InboundMessage
from shield_ai.memory.profile import ProfileStore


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

    async def handler(
        inbound: InboundMessage, *, anchor: int | None = None, branch: Any = None, quote: Any = None
    ) -> None:
        received.append(inbound)
        anchors.append(anchor)

    bot = ShieldBot(dev_guild_id=None, sync_state_path=tmp_path / "s", on_inbound=handler)
    await bot.on_message(FakeMessage("你好"))  # type: ignore[arg-type]
    await bot.close()
    assert [(m.command, m.text) for m in received] == [("問", "你好")]
    assert anchors == [42]  # 回答卡回覆這則訊息（#113）


async def test_reply_to_answer_card_passes_branch(tmp_path: Path) -> None:
    # 11 §2.2：回覆 bot 的回答卡加前綴，從那張卡片分支
    state = AnswerState(text="星巴克", done=True, follow_id=follow_custom_id("s1", 8))
    payload = render_answer(state, state.text).to_components()  # type: ignore[no-untyped-call]
    card = SimpleNamespace(
        author=SimpleNamespace(id=999, bot=True),
        components=[_component_factory(d) for d in payload],
        reference=None,
    )
    message = FakeMessage("&哪一家有插座？")
    message.guild = SimpleNamespace(id=1)  # type: ignore[assignment]
    reference = discord.MessageReference(message_id=3, channel_id=2)
    message.reference = reference  # type: ignore[assignment]
    branches: list[Any] = []

    async def handler(
        inbound: InboundMessage, *, anchor: int | None = None, branch: Any = None, quote: Any = None
    ) -> None:
        branches.append(branch)

    bot = ShieldBot(dev_guild_id=None, sync_state_path=tmp_path / "s", on_inbound=handler)
    bot._connection.user = SimpleNamespace(id=999)  # type: ignore[assignment]
    # Discord 沒附上被回覆的訊息時會去抓
    message.channel.fetch_message = AsyncMock(return_value=card)  # type: ignore[attr-defined]
    await bot.on_message(message)  # type: ignore[arg-type]
    bot._connection.user = None
    await bot.close()
    (branch,) = branches
    assert branch is not None and (branch.owner_id, branch.answer) == (8, "星巴克")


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
        # 接著問、📨 直接送出（D17）、📖 完整說明、👌 知道了、停止鈕、提問按鈕、下拉選單
        (handler, reset, stop, ask, {"ping", "ask", "help", "newchat"}, 7),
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


async def test_memory_controls_registered(tmp_path: Path) -> None:
    async def undo(user_id: int, memory_ids: Any) -> int:
        return 0

    async def open_panel(interaction: Any) -> None:
        pass

    bot = ShieldBot(
        dev_guild_id=None, sync_state_path=tmp_path / "s", on_undo=undo, memory_panel=open_panel
    )
    bot.tree.sync = AsyncMock()  # type: ignore[method-assign]
    await bot.setup_hook()
    assert {c.name for c in bot.tree.get_commands()} == {"ping", "memory"}
    # 復原、🔒 開啟
    assert len(bot._connection._view_store._dynamic_items) == 2
    await bot.close()


async def test_reply_to_ordinary_message_passes_quote(tmp_path: Path) -> None:
    # 11 §2.3：回覆別人的一般訊息，重新抓取那則訊息當成引用
    other = SimpleNamespace(
        author=SimpleNamespace(id=5, bot=False, display_name="sangege"),
        components=[],
        reference=None,
        content="羨慕了都用 Modded Mobile Discord",
        embeds=[],
        attachments=[],
        message_snapshots=[],
    )
    message = FakeMessage("&這是什麼")
    message.guild = SimpleNamespace(id=1)  # type: ignore[assignment]
    message.reference = discord.MessageReference(message_id=3, channel_id=2)  # type: ignore[assignment]
    message.channel.fetch_message = AsyncMock(return_value=other)  # type: ignore[attr-defined]
    calls: list[tuple[Any, Any]] = []

    async def handler(
        inbound: InboundMessage, *, anchor: int | None = None, branch: Any = None, quote: Any = None
    ) -> None:
        calls.append((branch, quote))

    bot = ShieldBot(dev_guild_id=None, sync_state_path=tmp_path / "s", on_inbound=handler)
    bot._connection.user = SimpleNamespace(id=999)  # type: ignore[assignment]
    await bot.on_message(message)  # type: ignore[arg-type]
    bot._connection.user = None
    await bot.close()
    [(branch, quote)] = calls
    assert branch is None
    assert (quote.author, quote.text) == ("sangege", "羨慕了都用 Modded Mobile Discord")


@pytest.mark.parametrize(("author_id", "refused"), [(5, True), (1, False)])
async def test_quote_refused_by_author_setting(
    tmp_path: Path, profile_store: ProfileStore, author_id: int, refused: bool
) -> None:
    # 11 §2.3 第 6 點：對方關閉「允許被引用」就不帶入；引用自己的訊息不受影響
    await profile_store.update(author_id, allow_quote=False)
    other = SimpleNamespace(
        author=SimpleNamespace(id=author_id, bot=False, display_name="sangege"),
        content="秘密",
        embeds=[],
        attachments=[],
        message_snapshots=[],
    )
    message = FakeMessage("&這是什麼")
    message.reference = discord.MessageReference(message_id=3, channel_id=2)  # type: ignore[assignment]
    message.channel.fetch_message = AsyncMock(return_value=other)  # type: ignore[attr-defined]
    quotes: list[Any] = []

    async def handler(inbound: InboundMessage, *, quote: Any = None, **_: Any) -> None:
        quotes.append(quote)

    bot = ShieldBot(
        dev_guild_id=None,
        sync_state_path=tmp_path / "s",
        on_inbound=handler,
        profiles=profile_store,
    )
    await bot.on_message(message)  # type: ignore[arg-type]
    await bot.close()
    assert (quotes[0] is REFUSED) is refused
    assert (quotes[0].text == "秘密") is not refused
