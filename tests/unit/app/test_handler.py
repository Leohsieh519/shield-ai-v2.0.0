import asyncio
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock

import discord

from shield_ai.agent.events import AgentEvent, TextDelta, TurnCompleted
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.agent.protocol import Answers
from shield_ai.app.handler import make_inbound_handler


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

    async def send(self, *, view: Any) -> FakeMessage:
        self.sent += 1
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


def inbound(scope: Scope) -> InboundMessage:
    return InboundMessage("discord", UserRef(1, "Leo"), scope, "台中天氣？")


async def test_sends_card_to_thread_or_channel() -> None:
    channels: dict[int, FakeChannel] = {10: FakeChannel(), 20: FakeChannel()}
    agent = FakeAgent([TextDelta("晴"), TurnCompleted(text="晴", model="m")])
    handle = make_inbound_handler(agent, channels.__getitem__)  # type: ignore[arg-type]

    await handle(inbound(Scope(channel_id=10, thread_id=20)))
    assert channels[20].sent == 1 and channels[10].sent == 0
    await handle(inbound(Scope(channel_id=10)))
    assert channels[10].sent == 1
    assert len(set(agent.sessions)) == 2  # 每次一個新的 session_id
    assert agent.cancelled == []


async def test_ignores_commands_other_than_ask() -> None:
    # `&新對話` 不能被當成空白問題送進 Agent（PR #56 審查意見）
    channel = FakeChannel()
    agent = FakeAgent([TurnCompleted(text="不該回答", model="m")])
    handle = make_inbound_handler(agent, lambda _: channel)  # type: ignore[arg-type,return-value]
    scope = Scope(channel_id=10)
    message = InboundMessage("discord", UserRef(1, "Leo"), scope, "", command="新對話")
    await handle(message)
    assert agent.sessions == [] and channel.sent == 0


async def test_deleted_card_cancels_agent() -> None:
    channel = FakeChannel(deleted=True)
    events: list[AgentEvent] = [TextDelta(str(i)) for i in range(50)]
    agent = FakeAgent(events, delay=0.05)
    handle = make_inbound_handler(agent, lambda _: channel)  # type: ignore[arg-type,return-value]
    await asyncio.wait_for(handle(inbound(Scope(channel_id=10))), timeout=5)
    assert agent.cancelled == agent.sessions
