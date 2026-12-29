"""執行一步裡的工具呼叫：檢查參數、搜尋次數與點數、並行執行、寫回結果（01 §5.3）。

依序呼叫 `prepare` → `admit` → `execute` → `settle`。核准與提問在 `AgentLoop` 決定。
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

import structlog
from pydantic import BaseModel, ValidationError

from shield_ai.agent.billing import NO_POINTS_FOR_TOOL, Charge, TurnBilling
from shield_ai.agent.delegate import DELEGATE
from shield_ai.agent.events import (
    AgentEvent,
    FileProduced,
    ToolCallFinished,
    ToolCallStarted,
    TurnFailed,
)
from shield_ai.agent.inbound import InboundMessage
from shield_ai.agent.review import Review
from shield_ai.agent.turn import Turn
from shield_ai.control.quotas import TOOL_POINTS, TrialQuota
from shield_ai.providers.base import Message, ToolCall
from shield_ai.tools.base import ToolContext, ToolResult, ToolSpec

log = structlog.get_logger(__name__)

NEXT_STEP = "換別的方法，或直接根據已知的資訊回答。"
"""通用的工具錯誤後面接這句，模型才知道下一步（#233 提案第 5 節）。"""
SEARCH_TOOL = "web_search"
RESEARCH_SKILL = "deep-research"
"""載入這個 Skill 的回合可以搜尋比較多次。"""
NO_MORE_SEARCHES = (
    "這次回答最多搜尋 {} 次，已經用完，這次沒有執行。不要再呼叫 web_search："
    "用 fetch_url 打開還沒讀的結果或網頁上的連結，再用手上的資料完成回答；查不到的直接說明。"
)

type Activity = ToolCallStarted | ToolCallFinished


@dataclass(slots=True)
class Prepared:
    call: ToolCall
    spec: ToolSpec | None
    args: BaseModel | None
    shown_args: dict[str, Any]
    error: str | None
    """還沒執行就失敗的原因（給模型看）。"""
    confirm: str | None = None
    """確認卡上的說明（`ToolSpec.confirm`，#586）。"""


def researching(turn: Turn) -> bool:
    """載入了詳細研究的 Skill；子 Agent 看派它出去的主回合。"""
    return RESEARCH_SKILL in (turn.main or turn).skills_loaded


def _validation_message(exc: ValidationError) -> str:
    parts = [
        f"{'.'.join(str(p) for p in e['loc']) or '(root)'}: {e['msg']}"
        for e in exc.errors(include_input=False)
    ]
    return "參數不正確：" + "；".join(parts)


def _tool_message(p: Prepared, result: ToolResult, searches_left: int) -> Message:
    """工具結果；執行過的搜尋後面告訴模型還剩幾次（#626）。"""
    content = result.content
    if p.call.name == SEARCH_TOOL and p.error is None:
        content += f"\n\n（這次回答還能搜尋 {searches_left} 次）"
    return Message("tool", content, tool_call_id=p.call.id)


def _note_sources(turn: Turn, result: ToolResult) -> None:
    """記下讀過的網址，回合完成時列在卡片上（#597）。只看過摘要的分開記。"""
    for known, urls in ((turn.sources, result.sources), (turn.found, result.seen)):
        known.extend(u for u in dict.fromkeys(urls) if u not in known)


class ToolRunner:
    def __init__(
        self,
        review: Review,
        *,
        quota: TrialQuota | None,
        billing: TurnBilling | None,
        delegate: Callable[..., Awaitable[ToolResult]] | None,
        max_searches: int,
        max_searches_research: int,
    ) -> None:
        """`delegate` 是 None 時沒有子 Agent 可以派。"""
        self._review = review
        self._quota = quota
        self._billing = billing
        self._delegate = delegate
        self._max_searches = max_searches
        self._max_searches_research = max_searches_research
        self._tool_lock = asyncio.Lock()

    def prepare(self, call: ToolCall, tools: dict[str, ToolSpec]) -> Prepared:
        spec = tools.get(call.name)
        if spec is None:
            return Prepared(call, None, None, {}, f"沒有名為 {call.name} 的工具")
        try:
            raw = json.loads(call.arguments or "{}")
        except json.JSONDecodeError:
            return Prepared(call, spec, None, {}, "參數不是合法的 JSON")
        if not isinstance(raw, dict):
            return Prepared(call, spec, None, {}, "參數必須是 JSON 物件")
        try:
            args = spec.args_model.model_validate(raw)
        except ValidationError as exc:
            return Prepared(call, spec, None, raw, _validation_message(exc))
        return Prepared(call, spec, args, raw, None)

    async def admit(self, turn: Turn, prepared: list[Prepared], ctx: ToolContext) -> int:
        """檢查搜尋次數與點數，不能執行的寫上原因。回傳還能搜尋幾次。

        子 Agent 用主任務的這個方法：次數一起算、點數共用一把鎖。
        """
        searches_left = self._limit_searches(turn, prepared)
        await self._charge_tools(prepared, turn.charge, ctx, turn.inbound)
        return searches_left

    def _limit_searches(self, turn: Turn, prepared: list[Prepared]) -> int:
        """一個回合最多搜尋幾次（#626）；到上限的不執行、不扣點，還能開網頁把回答寫完。
        回傳還剩幾次。
        """
        turn = turn.main or turn
        limit = self._max_searches_research if researching(turn) else self._max_searches
        for p in prepared:
            if p.call.name != SEARCH_TOOL or p.error is not None:
                continue
            if turn.searches >= limit:
                p.error = NO_MORE_SEARCHES.format(limit)
            else:
                turn.searches += 1
        return limit - turn.searches

    async def _charge_tools(
        self,
        prepared: list[Prepared],
        charge: Charge | None,
        ctx: ToolContext,
        inbound: InboundMessage,
    ) -> None:
        """搜尋與生圖先看點數夠不夠（#584），不夠的不執行、原因交回模型；要執行的各記一筆。

        子 Agent 用主任務的這個方法：同時派出的共用一把鎖，剩下的點數不會被重複花掉。
        """
        if self._quota is None:
            return
        async with self._tool_lock:
            costs: dict[str, int | None] = {}
            paid = [p for p in prepared if p.error is None and p.call.name in TOOL_POINTS]
            if paid and charge is not None and self._billing is not None:
                try:
                    prices = await self._quota.tool_points()
                    found = await self._billing.tool_costs(
                        charge, inbound, [prices[p.call.name] for p in paid]
                    )
                except Exception as exc:
                    # 讀不到點數時不執行（fail-closed）；回合不中斷，讓模型用文字回覆
                    log.error("tool_points_check_failed", error=type(exc).__name__)
                    for p in paid:
                        p.error = "暫時無法確認點數，這次沒有執行"
                else:
                    for p, cost in zip(paid, found, strict=True):
                        costs[p.call.id] = cost
                        if cost is None:
                            p.error = NO_POINTS_FOR_TOOL
            for p in prepared:
                if p.error is None:
                    await self._quota.record_tool(
                        ctx.user.id,
                        ctx.scope.guild_id,
                        ctx.session_id,
                        p.call.name,
                        costs.get(p.call.id),
                    )

    async def execute(
        self,
        prepared: list[Prepared],
        ctx: ToolContext,
        results: dict[str, ToolResult],
        durations: dict[str, float],
        tools: dict[str, ToolSpec],
        turn: Turn,
    ) -> AsyncIterator[AgentEvent]:
        """`parallel_safe` 的工具一起並行，其餘依序執行。

        結果寫進 `results`，耗時寫進 `durations`。
        """
        parallel = [p for p in prepared if p.spec is not None and p.spec.parallel_safe]
        serial = [p for p in prepared if p.spec is None or not p.spec.parallel_safe]
        activity: asyncio.Queue[Activity | None] | None = None
        for p in parallel:
            if p.spec is not None and p.spec.name == DELEGATE and self._delegate is not None:
                if activity is None:
                    activity = asyncio.Queue()
                run = partial(
                    self._delegate,
                    allowed=frozenset(tools),
                    call_id=p.call.id,
                    activity=activity,
                    turn=turn,
                )
                p.spec = replace(p.spec, func=run)
            yield ToolCallStarted(p.call.id, p.call.name, p.shown_args)
        batch = asyncio.gather(*(self._run(p, ctx, durations) for p in parallel))
        if activity is not None:
            # 這一步的子任務共用佇列；最後一個結束才放入結束標記。
            batch.add_done_callback(lambda _: activity.put_nowait(None))
            try:
                while (event := await activity.get()) is not None:
                    yield event
            finally:
                if not batch.done():
                    batch.cancel()
                    await asyncio.gather(batch, return_exceptions=True)
        done = await batch
        for p, result in zip(parallel, done, strict=True):
            results[p.call.id] = result
            yield self._finished(p, result)
        for p in serial:
            yield ToolCallStarted(p.call.id, p.call.name, p.shown_args)
            results[p.call.id] = await self._run(p, ctx, durations)
            yield self._finished(p, results[p.call.id])

    async def _run(self, p: Prepared, ctx: ToolContext, durations: dict[str, float]) -> ToolResult:
        started = time.monotonic()
        try:
            return await self._call(p, ctx)
        finally:
            durations[p.call.id] = time.monotonic() - started

    async def _call(self, p: Prepared, ctx: ToolContext) -> ToolResult:
        if p.error is not None or p.spec is None or p.args is None:
            return ToolResult(p.error or "", is_error=True)
        try:
            async with asyncio.timeout(p.spec.timeout_s):
                return await p.spec.func(p.args, ctx)
        except TimeoutError:
            return ToolResult(
                f"工具執行逾時（{p.spec.timeout_s:g} 秒）。{NEXT_STEP}", is_error=True
            )
        except Exception as exc:
            # 工具的任何失敗都交回給模型，讓它換方法；不讓整個回合中斷。
            log.warning("tool_failed", tool=p.call.name, error=type(exc).__name__)
            return ToolResult(f"工具執行失敗（{type(exc).__name__}）。{NEXT_STEP}", is_error=True)

    @staticmethod
    def _finished(p: Prepared, result: ToolResult) -> ToolCallFinished:
        if not result.is_error:
            return ToolCallFinished(p.call.id, p.call.name, ok=True)
        # 只有迴圈自己產生的原因可以直接給使用者看；工具回傳的錯誤內容可能含外部資料。
        reason = p.error if p.error is not None else "執行失敗"
        return ToolCallFinished(p.call.id, p.call.name, ok=False, error=reason)

    async def settle(
        self,
        turn: Turn,
        session_id: str,
        prepared: list[Prepared],
        results: dict[str, ToolResult],
        searches_left: int,
    ) -> list[FileProduced] | TurnFailed:
        """把結果寫回對話、記下來源，回傳審查通過、可以送出的檔案；被擋時回傳要回覆的訊息。"""
        turn.messages.extend(_tool_message(p, results[p.call.id], searches_left) for p in prepared)
        for p in prepared:
            _note_sources(turn, results[p.call.id])
        files = [f for p in prepared for f in results[p.call.id].files]
        if files and (blocked := await self._review.files(turn.inbound, session_id, files)):
            return blocked
        for file in files:
            if file.name not in turn.files:
                turn.files.append(file.name)
        return files
