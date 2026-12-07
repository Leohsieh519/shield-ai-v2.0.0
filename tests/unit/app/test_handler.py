import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock

import discord

from shield_ai.adapters.discord.commands import NEW_CHAT_REPLY
from shield_ai.adapters.discord.interactions import stop_custom_id
from shield_ai.agent.events import AgentEvent, TextDelta, TurnCompleted
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.agent.protocol import Answers
from shield_ai.app.handler import RunningAnswers, make_inbound_handler
from shield_ai.memory.session import ConversationMemory
from shield_ai.storage.conversations import ConversationRepo


class FakeMessage:
    def __init__(self, channel: "FakeChannel") -> None:
        self.channel = channel

    async def edit(self, *, view: Any) -> None:
        if self.channel.deleted:
            raise discord.NotFound(MagicMock(status=404, reason="x"), "Unknown Message")
        self.channel.edits += 1


class FakeChannel:
    def __init__(self, *, deleted: bool = False) -> None:
        self.deleted = deleted
        self.sent = 0
        self.edits = 0
        self.texts: list[str] = []
        self.references: list[discord.MessageReference | None] = []

    async def send(
        self,
        content: str | None = None,
        *,
        view: Any = None,
        reference: discord.MessageReference | None = None,
    ) -> FakeMessage:
        self.sent += 1
        self.references.append(reference)
        if content is not None:
            self.texts.append(content)
        return FakeMessage(self)


class FakeAgent:
    def __init__(self, events: list[AgentEvent], delay: float = 0) -> None:
        self.events = events
        self.delay = delay
        self.sessions: list[str] = []
        self.cancelled: list[str] = []

    async def run_turn(
        self, inbound: InboundMessage, *, session_id: str
    ) -> AsyncIterator[AgentEvent]:
        self.sessions.append(session_id)
        for event in self.events:
            await asyncio.sleep(self.delay)
            yield event

    def resume(self, session_id: str, answers: Answers) -> AsyncIterator[AgentEvent]:
        raise NotImplementedError

    async def cancel(self, session_id: str) -> None:
        self.cancelled.append(session_id)


async def no_reset(user_id: int, scope: Scope) -> None:
    raise AssertionError("不該重設對話")


def inbound(scope: Scope) -> InboundMessage:
    return InboundMessage("discord", UserRef(1, "Leo"), scope, "台中天氣？")


async def test_sends_card_to_thread_or_channel() -> None:
    channels: dict[int, FakeChannel] = {10: FakeChannel(), 20: FakeChannel()}
    agent = FakeAgent([TextDelta("晴"), TurnCompleted(text="晴", model="m")])
    handle = make_inbound_handler(agent, no_reset, channels.__getitem__, RunningAnswers(agent))  # type: ignore[arg-type]

    await handle(inbound(Scope(channel_id=10, thread_id=20)))
    assert channels[20].sent == 1 and channels[10].sent == 0
    await handle(inbound(Scope(channel_id=10)))
    assert channels[10].sent == 1
    assert len(set(agent.sessions)) == 2  # 每次一個新的 session_id
    assert agent.cancelled == []


async def test_slash_card_replies_to_confirmation_only_first_part() -> None:
    channel = FakeChannel()
    long_answer = "字" * 5000  # 超過一則訊息，拆成兩則
    agent = FakeAgent([TurnCompleted(text=long_answer, model="m")])
    handle = make_inbound_handler(agent, no_reset, {30: channel}.__getitem__, RunningAnswers(agent))  # type: ignore[arg-type]
    await handle(inbound(Scope(channel_id=10, thread_id=30)), anchor=555)
    assert channel.sent == 2
    first, second = channel.references
    assert first is not None and (first.message_id, first.channel_id) == (555, 30)
    assert first.fail_if_not_exists is False
    assert second is None


async def test_prefix_card_is_not_a_reply() -> None:
    channel = FakeChannel()
    agent = FakeAgent([TurnCompleted(text="晴", model="m")])
    handle = make_inbound_handler(agent, no_reset, lambda _: channel, RunningAnswers(agent))  # type: ignore[arg-type,return-value]
    await handle(inbound(Scope(channel_id=10)))
    assert channel.references == [None]


async def test_stop_button_cancels_only_while_running() -> None:
    channel = FakeChannel()
    agent = FakeAgent([TextDelta(str(i)) for i in range(20)], delay=0.05)
    running = RunningAnswers(agent)
    handle = make_inbound_handler(agent, no_reset, lambda _: channel, running)  # type: ignore[arg-type,return-value]
    task = asyncio.create_task(handle(inbound(Scope(channel_id=10))))
    await asyncio.sleep(0.1)
    (session_id,) = agent.sessions
    assert await running.stop(session_id) is True
    assert agent.cancelled == [session_id]
    await task
    assert await running.stop(session_id) is False  # 結束後不能再停止
    assert agent.cancelled == [session_id]


async def test_card_carries_stop_button_for_asker() -> None:
    views: list[Any] = []

    class RecordingChannel(FakeChannel):
        async def send(self, content: str | None = None, **kwargs: Any) -> FakeMessage:
            views.append(kwargs.get("view"))
            return await super().send(content, **kwargs)

    channel = RecordingChannel()
    agent = FakeAgent([TurnCompleted(text="晴", model="m")])
    handle = make_inbound_handler(agent, no_reset, lambda _: channel, RunningAnswers(agent))  # type: ignore[arg-type,return-value]
    await handle(inbound(Scope(channel_id=10)))
    first = json.dumps(views[0].to_components(), ensure_ascii=False)
    assert stop_custom_id(agent.sessions[0], 1) in first  # 第一次送出時還在思考中


async def test_ignores_unimplemented_commands() -> None:
    # 還沒實作的指令不能被當成空白問題送進 Agent（PR #56 審查意見）
    channel = FakeChannel()
    agent = FakeAgent([TurnCompleted(text="不該回答", model="m")])
    handle = make_inbound_handler(agent, no_reset, lambda _: channel, RunningAnswers(agent))  # type: ignore[arg-type,return-value]
    scope = Scope(channel_id=10)
    message = InboundMessage("discord", UserRef(1, "Leo"), scope, "", command="設定")
    await handle(message)
    assert agent.sessions == [] and channel.sent == 0


async def ask(memory: ConversationMemory, user_id: int, scope: Scope) -> None:
    await memory.save_turn(await memory.load(user_id, scope), "q", "a", None)


async def test_newchat_resets_only_own_conversation_here(
    conversation_repo: ConversationRepo,
) -> None:
    memory = ConversationMemory(conversation_repo)
    here = Scope(channel_id=10, guild_id=1)
    thread = Scope(channel_id=10, guild_id=1, thread_id=30)
    dm = Scope(channel_id=99)
    for user_id, scope in [(1, here), (2, here), (1, thread), (1, dm)]:
        await ask(memory, user_id, scope)

    channels = {10: FakeChannel(), 30: FakeChannel(), 99: FakeChannel()}
    agent = FakeAgent([TurnCompleted(text="不該回答", model="m")])
    handle = make_inbound_handler(agent, memory.reset, channels.__getitem__, RunningAnswers(agent))  # type: ignore[arg-type]
    await handle(InboundMessage("discord", UserRef(1, "Leo"), here, "", command="新對話"))

    assert (await memory.load(1, here)).is_new
    assert not (await memory.load(2, here)).is_new  # 同頻道其他人
    assert not (await memory.load(1, thread)).is_new  # 同一人在討論串
    assert not (await memory.load(1, dm)).is_new  # 同一人在私訊
    assert agent.sessions == []  # 不送進模型
    assert channels[10].texts == [f"<@1> {NEW_CHAT_REPLY}"]


async def test_newchat_in_thread_and_dm_replies_there() -> None:
    resets: list[tuple[int, Scope]] = []

    async def reset(user_id: int, scope: Scope) -> None:
        resets.append((user_id, scope))

    channels = {30: FakeChannel(), 99: FakeChannel()}
    agent = FakeAgent([])
    handle = make_inbound_handler(agent, reset, channels.__getitem__, RunningAnswers(agent))  # type: ignore[arg-type]
    thread = Scope(channel_id=10, guild_id=1, thread_id=30)
    dm = Scope(channel_id=99)
    await handle(InboundMessage("discord", UserRef(1, "Leo"), thread, "", command="新對話"))
    await handle(InboundMessage("discord", UserRef(1, "Leo"), dm, "", command="新對話"))
    assert resets == [(1, thread), (1, dm)]
    assert channels[30].texts == [f"<@1> {NEW_CHAT_REPLY}"]
    assert channels[99].texts == [NEW_CHAT_REPLY]  # 私訊不用標出是誰


async def test_deleted_card_cancels_agent() -> None:
    channel = FakeChannel(deleted=True)
    events: list[AgentEvent] = [TextDelta(str(i)) for i in range(50)]
    agent = FakeAgent(events, delay=0.05)
    handle = make_inbound_handler(agent, no_reset, lambda _: channel, RunningAnswers(agent))  # type: ignore[arg-type,return-value]
    await asyncio.wait_for(handle(inbound(Scope(channel_id=10))), timeout=5)
    assert agent.cancelled == agent.sessions
