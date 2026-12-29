"""派出子 Agent：進度轉送到主卡片、停止、整理結論（01 §5.6、#288）。

宣告與 `delegate` 工具在 `delegate.py`；真正執行的迴圈由 `AgentLoop` 提供（`StartSubAgent`）。
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import replace
from types import MappingProxyType

from shield_ai.agent.approvals import Approvals
from shield_ai.agent.ask_user import ASK_USER
from shield_ai.agent.delegate import DELEGATE, MAX_RESULT_CHARS, AgentSpec, DelegateArgs
from shield_ai.agent.events import (
    AgentEvent,
    ToolCallFinished,
    ToolCallStarted,
    TurnCompleted,
    TurnFailed,
)
from shield_ai.agent.inbound import InboundMessage
from shield_ai.agent.planner import PLAN_TOOL
from shield_ai.agent.tool_runner import Activity
from shield_ai.agent.tool_search import TOOL_SEARCH
from shield_ai.agent.turn import NO_ANSWER, Turn
from shield_ai.memory.writes import TurnWrites
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

type StartSubAgent = Callable[
    [AgentSpec, Sequence[ToolSpec], InboundMessage, str, Turn | None], AsyncIterator[AgentEvent]
]
"""用這些工具執行一個子任務，參數最後兩個是 session 與派它出去的主回合。"""


class SubAgents:
    def __init__(
        self,
        agents: Mapping[str, AgentSpec],
        start: StartSubAgent,
        approvals: Approvals,
        *,
        stopped: Callable[[str], bool],
        writes: TurnWrites | None,
        max_input_chars: int,
    ) -> None:
        """`stopped(session_id)`：使用者是不是已經按了停止。"""
        self._agents = agents
        self._start = start
        self._approvals = approvals
        self._stopped = stopped
        self._writes = writes
        self._max_input_chars = max_input_chars
        self._children: dict[str, set[asyncio.Task[ToolResult]]] = {}

    def cancel(self, session_id: str) -> None:
        for child in self._children.get(session_id, set()):
            child.cancel()

    async def delegate(
        self,
        args: DelegateArgs,
        ctx: ToolContext,
        *,
        tools: Mapping[str, ToolSpec] = MappingProxyType({}),
        call_id: str = "",
        activity: asyncio.Queue[Activity | None] | None = None,
        turn: Turn | None = None,
    ) -> ToolResult:
        spec = self._agents.get(args.agent)
        if spec is None:
            return ToolResult("沒有這個子 Agent", is_error=True)
        if self._stopped(ctx.session_id):
            return ToolResult("已停止", is_error=True)
        # 同一步的子模型可能使用相同的工具呼叫 ID。只轉送已提供的工具名稱，
        # 不把子任務的參數、錯誤原文或中間回答送到主卡片。
        active: dict[str, str] = {}

        def report(event: Activity) -> None:
            if activity is None:
                return
            key = f"{call_id}:{event.call_id}"
            name = f"{spec.name} › {event.name}"
            if isinstance(event, ToolCallStarted):
                active[key] = name
                activity.put_nowait(ToolCallStarted(key, name, {}))
            else:
                active.pop(key, None)
                activity.put_nowait(ToolCallFinished(key, name, ok=event.ok))

        task = asyncio.create_task(self._subtask(spec, args.task, ctx, tools, report, turn))
        running = self._children.setdefault(ctx.session_id, set())
        running.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if not self._stopped(ctx.session_id):
                raise
            return ToolResult("已停止", is_error=True)
        finally:
            # 逾時或被停止時，工具可能還沒送出結束事件。
            if activity is not None:
                for key, name in active.items():
                    activity.put_nowait(ToolCallFinished(key, name, ok=False))
            running.discard(task)
            if not running:
                self._children.pop(ctx.session_id, None)

    async def _subtask(
        self,
        spec: AgentSpec,
        task: str,
        ctx: ToolContext,
        offered: Mapping[str, ToolSpec],
        report: Callable[[Activity], None],
        main: Turn | None,
    ) -> ToolResult:
        if len(task) > self._max_input_chars:
            return ToolResult("子 Agent 任務過長", is_error=True)
        inbound = InboundMessage("discord", ctx.user, ctx.scope, task)
        tools: list[ToolSpec] = []
        for name in dict.fromkeys(spec.tools):
            if name not in offered or name in {ASK_USER, DELEGATE, PLAN_TOOL, TOOL_SEARCH}:
                continue
            tool = offered[name]
            if tool.risk is Risk.DANGEROUS or await self._approvals.needed(tool, inbound):
                continue
            tools.append(replace(tool, loading="always"))
        names = {t.name for t in tools}
        async for event in self._start(spec, tools, inbound, ctx.session_id, main):
            if isinstance(event, ToolCallStarted | ToolCallFinished) and event.name in names:
                report(event)
            if isinstance(event, TurnCompleted) and event.text.strip():
                if self._writes is not None:
                    self._writes.mark_external(ctx.session_id)
                return ToolResult.untrusted(
                    event.text[:MAX_RESULT_CHARS],
                    source=f"delegate:{spec.name}",
                    sources=event.sources,
                )
            if isinstance(event, TurnFailed) and event.message == NO_ANSWER:
                return ToolResult("子 Agent 沒有整理出結論", is_error=True)
        return ToolResult("子 Agent 執行失敗", is_error=True)
