"""從回答卡讀出公開的問答（11 §2.2）。"""

from typing import Any
from unittest.mock import MagicMock

import aiohttp
import discord
import pytest
from discord.components import _component_factory

from shield_ai.adapters.discord.branch import (
    MAX_PARTS,
    UNKNOWN_QUESTION,
    CardBranch,
    follow_custom_id,
    read_card,
    replied_card,
)
from shield_ai.adapters.discord.interactions import stop_custom_id
from shield_ai.adapters.discord.ui.cards.answer import AnswerState, render_answer

BOT = 999
OWNER = 7


def _not_found() -> discord.NotFound:
    return discord.NotFound(MagicMock(status=404, reason="x"), "Unknown Message")


class FakeChannel:
    def __init__(self, messages: dict[int, Any]) -> None:
        self.messages = messages

    async def fetch_message(self, message_id: int) -> Any:
        if message_id not in self.messages:
            raise _not_found()
        return self.messages[message_id]


class FakeMessage:
    def __init__(
        self,
        author_id: int,
        *,
        content: str = "",
        components: list[Any] | None = None,
        reply_to: int | None = None,
        channel: FakeChannel | None = None,
        bot: bool = False,
        guild: object | None = object(),
    ) -> None:
        self.author = type("A", (), {"id": author_id, "bot": bot})()
        self.content = content
        self.components = components or []
        self.reference = (
            None
            if reply_to is None
            else discord.MessageReference(message_id=reply_to, channel_id=10)
        )
        self.channel = channel or FakeChannel({})
        self.guild = guild


def card(state: AnswerState, **kwargs: Any) -> FakeMessage:
    """用真的卡片渲染結果，經過 Discord 元件解析，再包成訊息。"""
    payload = render_answer(state, state.text).to_components()  # type: ignore[no-untyped-call]
    components = [_component_factory(d) for d in payload]
    return FakeMessage(BOT, components=components, bot=True, **kwargs)


DONE = AnswerState(
    text="1. 星巴克\n2. 路易莎", status=None, done=True, follow_id=follow_custom_id("s1", OWNER)
)


async def test_reads_public_question_and_answer() -> None:
    asked = FakeMessage(OWNER, content="&問 推薦台中的咖啡廳")
    message = card(DONE, reply_to=5, channel=FakeChannel({5: asked}))
    branch = await read_card(message, BOT)  # type: ignore[arg-type]
    assert branch == CardBranch(OWNER, False, "推薦台中的咖啡廳", "1. 星巴克\n2. 路易莎")


async def test_card_of_an_assistant_keeps_who_answered() -> None:
    """自訂助理的卡片（#724）：標題不算答案，接著問時知道是哪一個助理。"""
    follow = follow_custom_id("a" * 32, 2**63, "builtin.copyeditor")  # 最長的情況也放得下
    state = AnswerState(text="Hi", status=None, done=True, follow_id=follow, assistant="🎓 老師")
    branch = await read_card(card(state), BOT)  # type: ignore[arg-type]
    assert branch is not None and branch.answer == "Hi"
    assert (branch.owner_id, branch.assistant) == (2**63, "builtin.copyeditor")
    assert "### 🎓 老師" in str(render_answer(state, "Hi").to_components())  # type: ignore[no-untyped-call]


async def test_dm_question_has_no_prefix() -> None:
    asked = FakeMessage(OWNER, content="推薦台中的咖啡廳", guild=None)
    message = card(DONE, reply_to=5, channel=FakeChannel({5: asked}))
    branch = await read_card(message, BOT)  # type: ignore[arg-type]
    assert branch is not None and branch.question == "推薦台中的咖啡廳"


async def test_question_unknown_for_slash_or_deleted() -> None:
    # `/問` 的卡片回覆的是 bot 自己的確認訊息，上面沒有問題（#111）
    confirmation = FakeMessage(BOT, content="-# 💬 回答在下方 ↓", bot=True)
    slash = card(DONE, reply_to=5, channel=FakeChannel({5: confirmation}))
    deleted = card(DONE, reply_to=6)
    no_reply = card(DONE)
    for message in (slash, deleted, no_reply):
        branch = await read_card(message, BOT)  # type: ignore[arg-type]
        assert branch is not None and branch.question == UNKNOWN_QUESTION
        assert branch.answer == "1. 星巴克\n2. 路易莎"


async def test_running_card_cannot_branch() -> None:
    running = AnswerState(text="查詢中", status=None, stop_id=stop_custom_id("s1", OWNER))
    branch = await read_card(card(running), BOT)  # type: ignore[arg-type]
    assert branch is not None and branch.running


async def test_not_an_answer_card() -> None:
    failed = card(AnswerState(text="查到一半", status=None, error="模型暫時無法使用"))
    assert await read_card(failed, BOT) is None  # type: ignore[arg-type]
    user_message = FakeMessage(OWNER, content="&問 你好")
    assert await read_card(user_message, BOT) is None  # type: ignore[arg-type]


def part(text: str, reply_to: int) -> FakeMessage:
    """長答案前面的幾則：有答案，沒有按鈕。"""
    state = AnswerState(text=text, status=None, done=True)
    payload = render_answer(state, text, last=False).to_components()  # type: ignore[no-untyped-call]
    components = [_component_factory(d) for d in payload]
    return FakeMessage(BOT, components=components, bot=True, reply_to=reply_to)


async def test_long_answer_is_read_back_from_all_its_messages() -> None:
    """長答案的按鈕在最後一則：以前只讀得到結尾，也看不到問題（#608）。"""
    channel = FakeChannel({5: FakeMessage(OWNER, content="&問 推薦咖啡廳")})
    channel.messages |= {6: part("第一段", 5), 7: part("第二段", 6)}
    for message in channel.messages.values():
        message.channel = channel
    last = card(DONE, reply_to=7, channel=channel)
    branch = await read_card(last, BOT)  # type: ignore[arg-type]
    assert branch is not None and branch.question == "推薦咖啡廳"
    assert branch.answer == "第一段\n\n第二段\n\n1. 星巴克\n2. 路易莎"

    del channel.messages[6]  # 中間有一則被刪掉：用讀得到的部分
    branch = await read_card(last, BOT)  # type: ignore[arg-type]
    assert branch is not None and branch.question == UNKNOWN_QUESTION
    assert branch.answer == "第二段\n\n1. 星巴克\n2. 路易莎"


async def test_long_answer_reading_stops() -> None:
    """太長時只讀最後幾則；上面是另一張回答卡時不接在一起。"""
    channel = FakeChannel({i: part(f"第{i}段", i - 1) for i in range(1, 21)})
    for message in channel.messages.values():
        message.channel = channel
    branch = await read_card(card(DONE, reply_to=20, channel=channel), BOT)  # type: ignore[arg-type]
    assert branch is not None and branch.answer.startswith("第14段")
    assert branch.answer.count("段") == MAX_PARTS - 1

    other = FakeChannel({3: card(DONE)})
    branch = await read_card(card(DONE, reply_to=3, channel=other), BOT)  # type: ignore[arg-type]
    assert branch is not None and branch.answer == DONE.text


async def test_replied_card_fetches_the_card() -> None:
    message = FakeMessage(8, reply_to=3, channel=FakeChannel({3: card(DONE)}))
    branch = await replied_card(message, BOT)  # type: ignore[arg-type]
    assert branch is not None and branch.owner_id == OWNER
    gone = FakeMessage(8, reply_to=4)
    assert await replied_card(gone, BOT) is None  # type: ignore[arg-type]
    assert await replied_card(FakeMessage(8), BOT) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "error",
    [discord.DiscordServerError(MagicMock(status=503), "x"), aiohttp.ServerDisconnectedError()],
)
async def test_discord_errors_do_not_drop_the_question(error: Exception) -> None:
    """Discord 出錯或斷線時照樣回答，只是少了卡片或卡片上的問題（#454）。"""

    class BrokenChannel(FakeChannel):
        async def fetch_message(self, message_id: int) -> Any:
            raise error

    reply = FakeMessage(8, reply_to=3, channel=BrokenChannel({}))
    assert await replied_card(reply, BOT) is None  # type: ignore[arg-type]
    branch = await read_card(card(DONE, reply_to=3, channel=BrokenChannel({})), BOT)  # type: ignore[arg-type]
    assert branch is not None and branch.question == UNKNOWN_QUESTION
