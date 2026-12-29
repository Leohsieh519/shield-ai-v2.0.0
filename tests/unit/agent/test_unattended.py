"""排程自動執行的回合（#586）：沒有人在場時的工具限制，不讀寫對話紀錄。"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest
from pydantic import BaseModel

from shield_ai.agent.events import AgentEvent, TurnCompleted, TurnFailed
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.agent.loop import AgentLoop
from shield_ai.agent.prompts import UNATTENDED
from shield_ai.agent.turn import Turn, dump, load
from shield_ai.memory.session import ConversationMemory
from shield_ai.providers.base import ChatChunk, ChatRequest, ToolCallDelta, Usage
from shield_ai.storage.conversations import ConversationRepo
from shield_ai.storage.sessions import SessionRepo
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

INBOUND = InboundMessage(
    "discord", UserRef(1, ""), Scope(5, bot_dm=True), "整理新聞", unattended=True
)


class FakeProvider:
    def __init__(self, *steps: list[ChatChunk]) -> None:
        self.steps = list(steps)
        self.requests: list[ChatRequest] = []

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self.requests.append(request)
        for chunk in self.steps.pop(0):
            await asyncio.sleep(0)
            yield chunk


def say(text: str) -> list[ChatChunk]:
    return [ChatChunk(text_delta=text), ChatChunk(usage=Usage(1, 1), finish_reason="stop")]


def call(name: str) -> list[ChatChunk]:
    delta = ToolCallDelta(0, id="c1", name=name, arguments_delta=json.dumps({}))
    return [ChatChunk(tool_call_delta=delta), ChatChunk(usage=Usage(1, 1))]


class Args(BaseModel):
    pass


def tool(name: str, risk: Risk, ran: list[str]) -> ToolSpec:
    async def func(args: Args, ctx: ToolContext) -> ToolResult:
        ran.append(name)
        return ToolResult("好")

    return ToolSpec(name=name, description=name, args_model=Args, func=func, risk=risk)


class AskAll:
    """要核准的工具：`create_file`（例如使用者開了「寫入前先問我」）。"""

    async def required(self, name: str, risk: Risk, **kwargs: Any) -> bool:
        return name == "create_file"


def agent(provider: FakeProvider, ran: list[str], **kwargs: Any) -> AgentLoop:
    confirmed = replace(tool("confirmed", Risk.NONE, ran), confirm=tool("x", Risk.NONE, ran).func)
    tools = [
        tool("search", Risk.READ_EXTERNAL, ran),
        tool("calc", Risk.NONE, ran),
        tool("create_file", Risk.WRITE, ran),
        tool("remember", Risk.WRITE, ran),
        tool("danger", Risk.DANGEROUS, ran),
        confirmed,
    ]
    return AgentLoop(provider, model="m", tools=tools, system_prompt="你是輝盾", **kwargs)


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [e async for e in events]


async def test_only_harmless_tools_are_offered(session_repo: SessionRepo) -> None:
    provider = FakeProvider(say("好了"))
    loop = agent(provider, [], sessions=session_repo)  # 有 sessions 就有 ask_user
    await collect(loop.run_turn(INBOUND, session_id="s"))
    [request] = provider.requests
    assert [t.name for t in request.tools] == ["search", "calc", "create_file"]
    assert UNATTENDED in [m.content for m in request.messages]


async def test_attended_turn_is_unchanged(session_repo: SessionRepo) -> None:
    provider = FakeProvider(say("好了"))
    loop = agent(provider, [], sessions=session_repo)
    await collect(loop.run_turn(replace(INBOUND, unattended=False), session_id="s"))
    [request] = provider.requests
    assert {"remember", "danger", "confirmed", "ask_user"} <= {t.name for t in request.tools}
    assert UNATTENDED not in [m.content for m in request.messages]


@pytest.mark.parametrize("name", ["remember", "danger", "confirmed", "ask_user"])
async def test_calling_a_withheld_tool_does_not_run(session_repo: SessionRepo, name: str) -> None:
    """模型硬要呼叫沒提供的工具：不執行、也不會停下來等人。"""
    ran: list[str] = []
    provider = FakeProvider(call(name), say("好了"))
    events = await collect(
        agent(provider, ran, sessions=session_repo).run_turn(INBOUND, session_id="s")
    )
    assert ran == [] and isinstance(events[-1], TurnCompleted)


async def test_tools_that_need_approval_are_withheld() -> None:
    provider = FakeProvider(say("好了"))
    await collect(agent(provider, [], approval=AskAll()).run_turn(INBOUND, session_id="s"))
    assert [t.name for t in provider.requests[0].tools] == ["search", "calc"]


async def test_unreadable_approval_rules_fail_closed() -> None:
    class Broken:
        async def required(self, name: str, risk: Risk, **kwargs: Any) -> bool:
            raise RuntimeError

    provider = FakeProvider(say("好了"))
    events = await collect(agent(provider, [], approval=Broken()).run_turn(INBOUND, session_id="s"))
    assert isinstance(events[-1], TurnFailed) and provider.requests == []


async def test_history_is_neither_read_nor_written(conversation_repo: ConversationRepo) -> None:
    memory = ConversationMemory(conversation_repo)
    talk = replace(INBOUND, unattended=False, text="我在準備面試")
    provider = FakeProvider(say("加油"), say("今天的新聞"), say("好"))
    loop = agent(provider, [], memory=memory)
    await collect(loop.run_turn(talk, session_id="a"))
    await collect(loop.run_turn(INBOUND, session_id="b"))
    assert "我在準備面試" not in str(provider.requests[1].messages)
    await collect(loop.run_turn(replace(talk, text="繼續"), session_id="c"))
    seen = str(provider.requests[2].messages)
    assert "我在準備面試" in seen and "今天的新聞" not in seen


def test_state_keeps_unattended() -> None:
    """bot 重啟後按「繼續」，工具限制照樣有效；舊的紀錄沒有這一項。"""
    raw = dump(Turn(INBOUND, [], None))
    turn = load(raw)
    assert turn is not None and turn.inbound.unattended
    old = json.loads(raw)
    del old["inbound"]["unattended"]
    turn = load(json.dumps(old))
    assert turn is not None and not turn.inbound.unattended
