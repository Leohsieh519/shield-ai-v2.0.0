"""`DANGEROUS` 工具的人工核准（07 §7，#269）：FakeProvider 依腳本回應，不打真實 API。"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.agent.approvals import APPROVAL_TTL, DENIED
from shield_ai.agent.events import (
    AgentEvent,
    ApprovalRequested,
    FileProduced,
    ToolCallFinished,
    ToolCallStarted,
    TurnCompleted,
    TurnFailed,
)
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.agent.loop import AgentLoop
from shield_ai.agent.turn import load
from shield_ai.memory.episodes import Finished
from shield_ai.memory.session import ConversationMemory
from shield_ai.providers.base import ChatChunk, ChatRequest, ToolCallDelta, Usage
from shield_ai.safety.moderation.base import CategoryScore
from shield_ai.safety.moderation.categories import Category
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.storage.audit import AuditRepo
from shield_ai.storage.conversations import ConversationRepo
from shield_ai.storage.sessions import SessionRepo
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

INBOUND = InboundMessage("discord", UserRef(1, "Leo"), Scope(channel_id=2), "幫我跑一下")
ENDED = TurnFailed("這個核准已經結束或過期了，請重新提問。")


def text(answer: str) -> list[ChatChunk]:
    return [ChatChunk(text_delta=answer), ChatChunk(usage=Usage(10, 5), finish_reason="stop")]


def calls(*items: tuple[str, str, dict[str, Any]], say: str = "") -> list[ChatChunk]:
    chunks = [ChatChunk(text_delta=say)] if say else []
    for i, (call_id, name, args) in enumerate(items):
        chunks.append(ChatChunk(tool_call_delta=ToolCallDelta(i, id=call_id, name=name)))
        chunks.append(ChatChunk(tool_call_delta=ToolCallDelta(i, arguments_delta=json.dumps(args))))
    return [*chunks, ChatChunk(usage=Usage(10, 5), finish_reason="tool_calls")]


class FakeProvider:
    def __init__(self, *steps: list[ChatChunk]) -> None:
        self.steps = list(steps)
        self.requests: list[ChatRequest] = []

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self.requests.append(request)
        for chunk in self.steps.pop(0):
            await asyncio.sleep(0)
            yield chunk


class Args(BaseModel):
    value: str
    api_key: str = ""


def tool(name: str, ran: list[str], *, risk: Risk = Risk.NONE) -> ToolSpec:
    async def func(args: Args, ctx: ToolContext) -> ToolResult:
        ran.append(f"{name}:{args.value}")
        return ToolResult(f"{name} 完成")

    return ToolSpec(name=name, description=name, args_model=Args, func=func, risk=risk)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 18, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def agent(
    provider: FakeProvider, sessions: SessionRepo | None, ran: list[str], **kwargs: Any
) -> AgentLoop:
    """每次新建一個：核准的狀態只在 DB，bot 重啟後照樣能繼續。"""
    return AgentLoop(
        provider,
        model="m",
        model_name="Fake",
        tools=[tool("danger", ran, risk=Risk.DANGEROUS), tool("echo", ran)],
        system_prompt="你是輝盾",
        sessions=sessions,
        clock=kwargs.pop("clock", None) or Clock(),
        **kwargs,
    )


async def collect(events: AsyncIterator[AgentEvent]) -> list[AgentEvent]:
    return [e async for e in events]


def tool_messages(request: ChatRequest) -> dict[str, str]:
    return {m.tool_call_id or "": m.content for m in request.messages if m.role == "tool"}


DANGER = ("c1", "danger", {"value": "x", "api_key": "sk-secret"})


async def test_dangerous_tool_waits_for_approval(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    provider = FakeProvider(calls(DANGER, ("c2", "echo", {"value": "y"}), say="要執行一段程式"))
    events = await collect(agent(provider, session_repo, ran).run_turn(INBOUND, session_id="s1"))
    # 同一步的其他工具照常執行，需要核准的不執行
    assert ran == ["echo:y"]
    event = events[-1]
    assert isinstance(event, ApprovalRequested)
    assert (event.call_id, event.tool, event.risk, event.reason) == (
        "c1",
        "danger",
        Risk.DANGEROUS,
        "要執行一段程式",
    )
    assert '"value": "x"' in event.preview
    assert "sk-secret" not in event.preview  # 金鑰類欄位遮掉
    assert await session_repo.peek_approval("s1") is not None


async def test_allow_once_runs_and_asks_again_next_time(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    provider = FakeProvider(
        calls(DANGER), calls(("c3", "danger", {"value": "z"})), text("不會用到")
    )
    await collect(agent(provider, session_repo, ran).run_turn(INBOUND, session_id="s1"))
    events = await collect(agent(provider, session_repo, ran).approve("s1", "c1", "once"))
    assert ran == ["danger:x"]
    assert ToolCallStarted("c1", "danger", DANGER[2]) in events
    assert ToolCallFinished("c1", "danger", ok=True) in events
    assert tool_messages(provider.requests[1])["c1"] == "danger 完成"
    # 只允許這一次：同一個工具再呼叫還是要問
    assert isinstance(events[-1], ApprovalRequested) and events[-1].call_id == "c3"


async def test_allow_for_session_stops_asking(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    provider = FakeProvider(calls(DANGER), calls(("c3", "danger", {"value": "z"})), text("好了"))
    await collect(agent(provider, session_repo, ran).run_turn(INBOUND, session_id="s1"))
    events = await collect(agent(provider, session_repo, ran).approve("s1", "c1", "session"))
    assert ran == ["danger:x", "danger:z"]
    assert not any(isinstance(e, ApprovalRequested) for e in events)
    assert isinstance(events[-1], TurnCompleted) and events[-1].text == "好了"


async def test_deny_tells_the_model(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    provider = FakeProvider(calls(DANGER), text("那我換個方法"))
    await collect(agent(provider, session_repo, ran).run_turn(INBOUND, session_id="s1"))
    events = await collect(agent(provider, session_repo, ran).approve("s1", "c1", "deny"))
    assert ran == []
    assert ToolCallFinished("c1", "danger", ok=False, error=DENIED) in events
    assert tool_messages(provider.requests[1])["c1"] == DENIED
    assert isinstance(events[-1], TurnCompleted)


async def test_expired_approval_does_not_run(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    clock = Clock()
    provider = FakeProvider(calls(DANGER))
    await collect(
        agent(provider, session_repo, ran, clock=clock).run_turn(INBOUND, session_id="s1")
    )
    clock.now += APPROVAL_TTL + timedelta(seconds=1)
    events = await collect(
        agent(provider, session_repo, ran, clock=clock).approve("s1", "c1", "once")
    )
    assert events == [TurnFailed("這個核准已經逾時，操作沒有執行。請重新提問。")]
    assert ran == []


async def test_approval_is_decided_only_once(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    provider = FakeProvider(calls(DANGER), text("好了"))
    await collect(agent(provider, session_repo, ran).run_turn(INBOUND, session_id="s1"))
    await collect(agent(provider, session_repo, ran).approve("s1", "c1", "once"))
    again = await collect(agent(provider, session_repo, ran).approve("s1", "c1", "once"))
    assert again == [ENDED]
    assert ran == ["danger:x"]


async def test_wrong_call_id_keeps_waiting(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    provider = FakeProvider(calls(DANGER))
    await collect(agent(provider, session_repo, ran).run_turn(INBOUND, session_id="s1"))
    events = await collect(agent(provider, session_repo, ran).approve("s1", "old", "once"))
    assert events == [ENDED]
    assert await session_repo.peek_approval("s1") is not None


async def test_cancel_removes_waiting_approval(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    provider = FakeProvider(calls(DANGER))
    loop = agent(provider, session_repo, ran)
    await collect(loop.run_turn(INBOUND, session_id="s1"))
    await loop.cancel("s1")
    assert await collect(agent(provider, session_repo, ran).approve("s1", "c1", "once")) == [ENDED]


async def test_only_one_approval_per_step(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    provider = FakeProvider(calls(DANGER, ("c2", "danger", {"value": "y"})), text("好了"))
    await collect(agent(provider, session_repo, ran).run_turn(INBOUND, session_id="s1"))
    await collect(agent(provider, session_repo, ran).approve("s1", "c1", "once"))
    assert ran == ["danger:x"]
    assert "一次只能請使用者核准一個操作" in tool_messages(provider.requests[1])["c2"]


async def test_without_session_store_never_runs() -> None:
    ran: list[str] = []
    provider = FakeProvider(calls(DANGER), text("沒辦法"))
    events = await collect(agent(provider, None, ran).run_turn(INBOUND, session_id="s1"))
    assert ran == []
    assert "需要使用者核准" in tool_messages(provider.requests[1])["c1"]
    assert isinstance(events[-1], TurnCompleted)


async def test_decision_is_audited(
    session_repo: SessionRepo, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    ran: list[str] = []
    audit = AuditRepo(db_sessions)
    provider = FakeProvider(calls(DANGER), text("那我換個方法"))
    await collect(agent(provider, session_repo, ran).run_turn(INBOUND, session_id="s1"))
    await collect(agent(provider, session_repo, ran, audit=audit).approve("s1", "c1", "deny"))
    [row] = await audit.recent(10)
    assert (row.actor_id, row.action, row.target) == (1, "tool_approval", "danger")
    assert row.new == {"decision": "deny", "session_id": "s1"}


async def test_request_is_audited(
    session_repo: SessionRepo, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    """要求核准也寫一筆：逾時沒人按的就是「有要求、沒有決定」（#279）。"""
    audit = AuditRepo(db_sessions)
    provider = FakeProvider(calls(DANGER))
    await collect(agent(provider, session_repo, [], audit=audit).run_turn(INBOUND, session_id="s1"))
    [row] = await audit.recent(10)
    assert (row.actor_id, row.action, row.target) == (1, "tool_approval_requested", "danger")
    assert row.new == {"session_id": "s1"}


class Policy:
    """`ApprovalPolicy` 的 fake：`echo` 要核准；記下問了什麼。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.asked: list[tuple[str, Risk, int | None, int | None, int]] = []

    async def required(
        self, tool: str, risk: Risk, *, guild_id: int | None, channel_id: int | None, user_id: int
    ) -> bool:
        if self.fail:
            raise RuntimeError("db down")
        self.asked.append((tool, risk, guild_id, channel_id, user_id))
        return tool == "echo"


async def test_policy_decides_which_calls_need_approval(session_repo: SessionRepo) -> None:
    """注入 `ApprovalPolicy` 時由它決定（風險等級覆寫、WRITE 也先問，#279）。"""
    ran: list[str] = []
    policy = Policy()
    provider = FakeProvider(calls(("c2", "echo", {"value": "y"})))
    inbound = InboundMessage(
        "discord", UserRef(1, "Leo"), Scope(channel_id=2, guild_id=9), "幫我跑一下"
    )
    events = await collect(
        agent(provider, session_repo, ran, approval=policy).run_turn(inbound, session_id="s1")
    )
    assert ran == []
    assert isinstance(events[-1], ApprovalRequested) and events[-1].tool == "echo"
    assert ("echo", Risk.NONE, 9, 2, 1) in policy.asked


async def test_policy_failure_runs_nothing(session_repo: SessionRepo) -> None:
    """讀不到核准規則時不執行（fail-closed）：放行等於要核准的工具不經核准就執行。"""
    ran: list[str] = []
    provider = FakeProvider(calls(("c2", "echo", {"value": "y"})))
    events = await collect(
        agent(provider, session_repo, ran, approval=Policy(fail=True)).run_turn(
            INBOUND, session_id="s1"
        )
    )
    assert ran == []
    assert events[-1] == TurnFailed("服務暫時無法使用，請稍後再試", retryable=True)


class Guard:
    """回答裡有 `needle` 就擋下。"""

    name = "stub"

    def __init__(self, needle: str) -> None:
        self.needle = needle

    async def classify(
        self, text_: str, *, response: str | None = None
    ) -> tuple[CategoryScore, ...]:
        if response is not None and self.needle in response:
            return (CategoryScore(Category.MINORS, 1.0),)
        return ()


async def test_approval_card_text_is_moderated(session_repo: SessionRepo) -> None:
    # 理由與參數是模型寫的、會顯示在核准卡上：被擋時不顯示、不存等待狀態
    ran: list[str] = []
    provider = FakeProvider(calls(DANGER, say="危險的理由"))
    loop = agent(provider, session_repo, ran, moderator=Moderator([Guard("危險的理由")]))
    events = await collect(loop.run_turn(INBOUND, session_id="s1"))
    assert events[-1] == TurnFailed("⚠️ 這個回答不符合使用規範，已經移除。")
    assert await session_repo.peek_approval("s1") is None


async def test_files_from_an_approved_tool_go_to_episodes(
    session_repo: SessionRepo, conversation_repo: ConversationRepo
) -> None:
    # 核准後才產生的檔案，和一般步驟產生的一樣要記進回顧記憶（#359）
    async def make(args: Args, ctx: ToolContext) -> ToolResult:
        return ToolResult("已產生", files=(FileProduced("a.md", data=b"# hi"),))

    finished: list[Finished] = []
    spy = SimpleNamespace(schedule=finished.append)
    loop = AgentLoop(
        FakeProvider(calls(("c1", "make", {"value": "x"})), text("好了")),
        model="m",
        model_name="Fake",
        tools=[ToolSpec("make", "產生檔案", Args, make, Risk.DANGEROUS)],
        system_prompt="你是輝盾",
        sessions=session_repo,
        clock=Clock(),
        memory=ConversationMemory(conversation_repo),
        episodes=spy,  # type: ignore[arg-type]
    )
    await collect(loop.run_turn(INBOUND, session_id="s1"))
    events = await collect(loop.approve("s1", "c1", "once"))
    assert isinstance(events[-1], TurnCompleted)
    assert [task.files for task in finished] == [("a.md",)]


async def test_files_from_an_approved_tool_are_moderated(session_repo: SessionRepo) -> None:
    # 核准的是「執行這個操作」，產生的內容照樣要審查才能送出（#84）
    async def make(args: Args, ctx: ToolContext) -> ToolResult:
        return ToolResult("已產生", files=(FileProduced("a.md", data="壞內容".encode()),))

    provider = FakeProvider(calls(("c1", "make", {"value": "x"})), text("不該被呼叫"))
    loop = AgentLoop(
        provider,
        model="m",
        tools=[ToolSpec("make", "產生檔案", Args, make, Risk.DANGEROUS)],
        system_prompt="你是輝盾",
        sessions=session_repo,
        clock=Clock(),
        moderator=Moderator([Guard("壞內容")]),
    )
    await collect(loop.run_turn(INBOUND, session_id="s1"))
    events = await collect(loop.approve("s1", "c1", "once"))
    assert events[-1] == TurnFailed("⚠️ 這個回答不符合使用規範，已經移除。")
    assert not any(isinstance(e, FileProduced) for e in events)
    assert len(provider.requests) == 1


def confirmed_agent(
    provider: FakeProvider, sessions: SessionRepo | None, ran: list[str], **kwargs: Any
) -> AgentLoop:
    """`remind` 是要本人確認的工具（#586）；`bad` 開頭的值在確認前就知道不行。"""

    async def confirm(args: Args, ctx: ToolContext) -> ToolResult:
        assert ctx.user.id == 1
        if args.value.startswith("bad"):
            return ToolResult("時間已經過了", is_error=True)
        return ToolResult(f"建立「{args.value}」嗎？")

    spec = replace(tool("remind", ran, risk=Risk.WRITE), confirm=confirm)
    return AgentLoop(
        provider,
        model="m",
        model_name="Fake",
        tools=[spec],
        system_prompt="你是輝盾",
        sessions=sessions,
        clock=Clock(),
        **kwargs,
    )


async def test_confirm_tool_always_asks_the_owner(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    provider = FakeProvider(
        calls(("c1", "remind", {"value": "a"})), calls(("c2", "remind", {"value": "b"}))
    )
    events = await collect(
        confirmed_agent(provider, session_repo, ran).run_turn(INBOUND, session_id="s1")
    )
    event = events[-1]
    assert isinstance(event, ApprovalRequested) and event.confirm == "建立「a」嗎？"
    stored = await session_repo.peek_approval("s1")
    assert stored is not None
    turn = load(stored.state)
    assert turn is not None and turn.approval_personal and ran == []
    # 偽造的「本任務都允許」也只算這一次
    events = await collect(
        confirmed_agent(provider, session_repo, ran).approve("s1", "c1", "session")
    )
    assert ran == ["remind:a"]
    assert isinstance(events[-1], ApprovalRequested) and events[-1].call_id == "c2"


async def test_confirm_error_goes_back_to_the_model(session_repo: SessionRepo) -> None:
    ran: list[str] = []
    provider = FakeProvider(
        calls(("c1", "remind", {"value": "bad"}), ("c2", "remind", {"value": "b"})), text("x")
    )
    events = await collect(
        confirmed_agent(provider, session_repo, ran).run_turn(INBOUND, session_id="s1")
    )
    # 第一個不能做就不問它，改問下一個
    assert isinstance(events[-1], ApprovalRequested) and events[-1].call_id == "c2"
    await collect(confirmed_agent(provider, session_repo, ran).approve("s1", "c2", "deny"))
    assert tool_messages(provider.requests[1]) == {"c1": "時間已經過了", "c2": DENIED}
    assert ran == []


async def test_confirm_tool_never_runs_without_sessions() -> None:
    ran: list[str] = []
    provider = FakeProvider(calls(("c1", "remind", {"value": "a"})), text("沒辦法"))
    await collect(confirmed_agent(provider, None, ran).run_turn(INBOUND, session_id="s1"))
    assert ran == []


async def test_confirm_text_is_moderated(session_repo: SessionRepo) -> None:
    provider = FakeProvider(calls(("c1", "remind", {"value": "很壞的內容"})))
    loop = confirmed_agent(provider, session_repo, [], moderator=Moderator([Guard("很壞的內容")]))
    events = await collect(loop.run_turn(INBOUND, session_id="s1"))
    assert isinstance(events[-1], TurnFailed)
    assert await session_repo.peek_approval("s1") is None
