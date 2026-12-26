from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord
import pytest
from discord.components import _component_factory

from shield_ai.adapters.discord.branch import follow_custom_id
from shield_ai.adapters.discord.client import ShieldBot, ping
from shield_ai.adapters.discord.interactions import stop_custom_id
from shield_ai.adapters.discord.ui.cards.answer import AnswerState, render_answer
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
        # 右鍵選單三個（#290）也只在有 Agent 時註冊
        (
            handler,
            reset,
            stop,
            ask,
            {
                "ping",
                "ask",
                "help",
                "newchat",
                "Summarize with Shield AI",
                "Translate",
                "Send to Agent",
            },
            7,
        ),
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
        bot.tree.fetch_commands = AsyncMock(return_value=[])  # type: ignore[method-assign]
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
    bot.tree.fetch_commands = AsyncMock(return_value=[])  # type: ignore[method-assign]
    await bot.setup_hook()
    assert {c.name for c in bot.tree.get_commands()} == {"ping", "memory"}
    # 復原、🔒 開啟
    assert len(bot._connection._view_store._dynamic_items) == 2
    await bot.close()


async def test_tasks_panel_registered(tmp_path: Path) -> None:
    async def open_panel(interaction: Any) -> None:
        pass

    bot = ShieldBot(dev_guild_id=None, sync_state_path=tmp_path / "s", tasks_panel=open_panel)
    bot.tree.sync = AsyncMock()  # type: ignore[method-assign]
    bot.tree.fetch_commands = AsyncMock(return_value=[])  # type: ignore[method-assign]
    await bot.setup_hook()
    assert {c.name for c in bot.tree.get_commands()} == {"ping", "tasks"}
    # `&任務` 的「🔒 開啟」
    assert len(bot._connection._view_store._dynamic_items) == 1
    await bot.close()


async def test_task_button_registered_and_start_hook_runs_once(tmp_path: Path) -> None:
    started: list[bool] = []

    async def on_task(interaction: Any, session_id: str, action: str) -> None:
        pass

    async def on_start() -> None:
        started.append(True)

    bot = ShieldBot(
        dev_guild_id=None, sync_state_path=tmp_path / "s", on_task=on_task, on_start=on_start
    )
    bot.tree.sync = AsyncMock()  # type: ignore[method-assign]
    bot.tree.fetch_commands = AsyncMock(return_value=[])  # type: ignore[method-assign]
    await bot.setup_hook()
    assert len(bot._connection._view_store._dynamic_items) == 1  # 繼續 / 停止（#255）
    assert started == [True]
    await bot.close()


@pytest.mark.parametrize("sent_from_hint", [False, True])
async def test_reply_to_ordinary_message_passes_quote(tmp_path: Path, sent_from_hint: bool) -> None:
    # 11 §2.3：回覆別人的一般訊息，重新抓取那則訊息當成引用；
    # D17 提示的「直接用 &問 送出」也一樣（11 §1.4）
    other = SimpleNamespace(
        author=SimpleNamespace(id=5, bot=False, display_name="sangege"),
        components=[],
        stickers=[],
        poll=None,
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
    if sent_from_hint:
        await bot._ask_message(message, "這是什麼")  # type: ignore[arg-type]
    else:
        await bot.on_message(message)  # type: ignore[arg-type]
    bot._connection.user = None
    await bot.close()
    [(branch, quote)] = calls
    assert branch is None
    assert (quote.author, quote.text) == ("sangege", "羨慕了都用 Modded Mobile Discord")


# ── 回覆 bot 的回答卡不用前綴（#304）──


def answer_card(*, bot_id: int = 999) -> SimpleNamespace:
    state = AnswerState(text="星巴克", done=True, follow_id=follow_custom_id("s1", 8))
    payload = render_answer(state, state.text).to_components()  # type: ignore[no-untyped-call]
    return SimpleNamespace(
        author=SimpleNamespace(id=bot_id, bot=True),
        components=[_component_factory(d) for d in payload],
        reference=None,
    )


async def reply_without_prefix(
    tmp_path: Path, content: str, replied: Any
) -> list[tuple[InboundMessage, Any]]:
    """伺服器裡回覆 `replied`、沒加前綴；`replied` 是 Discord 附在訊息上的那份。"""
    message = FakeMessage(content)
    message.guild = SimpleNamespace(id=1)  # type: ignore[assignment]
    reference = discord.MessageReference(message_id=3, channel_id=2)
    reference.resolved = replied
    message.reference = reference  # type: ignore[assignment]
    message.channel.fetch_message = AsyncMock(return_value=replied)  # type: ignore[attr-defined]
    calls: list[tuple[InboundMessage, Any]] = []

    async def handler(
        inbound: InboundMessage, *, anchor: int | None = None, branch: Any = None, quote: Any = None
    ) -> None:
        calls.append((inbound, branch))

    async def no_channels(guild_id: int) -> frozenset[int]:
        return frozenset()

    async def no_hint(guild_id: int) -> bool:
        return False

    bot = ShieldBot(
        dev_guild_id=None,
        sync_state_path=tmp_path / "s",
        on_inbound=handler,
        reply_channels=no_channels,
        mention_hint=no_hint,
    )
    bot._connection.user = SimpleNamespace(id=999)  # type: ignore[assignment]
    await bot.on_message(message)  # type: ignore[arg-type]
    bot._connection.user = None
    await bot.close()
    return calls


async def test_reply_to_answer_card_without_prefix_continues(tmp_path: Path) -> None:
    # 不用前綴、沒開 @回覆頻道也算；@bot 會被去掉
    for content in ("哪一家有插座？", "<@999> 哪一家有插座？"):
        [(inbound, branch)] = await reply_without_prefix(tmp_path, content, answer_card())
        assert (inbound.command, inbound.text) == ("問", "哪一家有插座？")
        assert (branch.owner_id, branch.answer) == (8, "星巴克")


async def test_reply_without_prefix_that_does_not_trigger(tmp_path: Path) -> None:
    # 只有表情符號、貼圖（沒有文字）、空白
    for content in ("👍", "<:ok:123> 🎉", "", "   "):
        assert await reply_without_prefix(tmp_path, content, answer_card()) == [], content
    # 回覆 bot 的非回答卡（提示、沒有按鈕的訊息）、別人的訊息
    hint = SimpleNamespace(author=SimpleNamespace(id=999, bot=True), components=[], reference=None)
    other = answer_card(bot_id=5)
    for replied in (hint, other):
        assert await reply_without_prefix(tmp_path, "這是什麼", replied) == []


async def test_reply_to_running_card_without_prefix_passes_running_branch(tmp_path: Path) -> None:
    # 執行中的卡片（只有停止鈕）也算回答卡：交給 handler 回「這個任務還在進行」，不會沒反應
    stop = {"type": 2, "style": 4, "label": "停止", "custom_id": stop_custom_id("s1", 8)}
    running = SimpleNamespace(
        author=SimpleNamespace(id=999, bot=True),
        components=[_component_factory({"type": 1, "components": [stop]})],
        reference=None,
    )
    [(inbound, branch)] = await reply_without_prefix(tmp_path, "好了嗎？", running)
    assert inbound.text == "好了嗎？"
    assert branch.running is True
