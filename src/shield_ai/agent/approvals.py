"""工具核准：哪些呼叫要使用者核准、核准卡的內容與稽核紀錄（01 §6.2、07 §7，#269、#279）。

存下等待核准的狀態、決定後繼續回合在 `AgentLoop`。
"""

import json
from datetime import timedelta
from typing import Any

import structlog

from shield_ai.agent.events import ApprovalRequested
from shield_ai.agent.inbound import InboundMessage
from shield_ai.agent.protocol import Decision
from shield_ai.agent.tool_runner import Prepared
from shield_ai.agent.turn import Turn
from shield_ai.control.approval import ApprovalPolicy
from shield_ai.control.audit import Audit
from shield_ai.observability.logging import masked
from shield_ai.tools.base import Risk, ToolContext, ToolSpec

log = structlog.get_logger(__name__)

APPROVAL_TTL = timedelta(minutes=30)
"""等待核准多久後過期；過期後操作不執行（逾時視為拒絕，01 §6.2）。"""
PREVIEW_CHARS = 1000
"""核准卡參數預覽的長度上限（#269）。"""
REASON_CHARS = 300
"""核准卡上模型寫的理由的長度上限。"""
DENIED = "使用者拒絕了這個操作，沒有執行。不要再呼叫同一個操作；換別的方法，或直接回答。"
"""拒絕時交回模型的工具結果（07 §7）。"""


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _preview(args: dict[str, Any]) -> str:
    """核准卡的參數預覽：名稱像金鑰的欄位遮掉，太長的截斷。"""
    return _clip(json.dumps(masked(args), ensure_ascii=False, indent=2), PREVIEW_CHARS)


def approval_event(p: Prepared, text: str) -> ApprovalRequested:
    """核准卡的內容；`text` 是模型呼叫工具前寫的理由。"""
    assert p.spec is not None
    return ApprovalRequested(
        p.call.id,
        p.spec.name,
        _preview(p.shown_args),
        p.spec.risk,
        _clip(text, REASON_CHARS),
        p.confirm,
    )


class Approvals:
    def __init__(
        self, policy: ApprovalPolicy | None, audit: Audit | None, *, can_wait: bool
    ) -> None:
        """`can_wait` 是 False 時沒有地方存等待核准的狀態，要核准的工具一律不執行。"""
        self._policy = policy
        self._audit = audit
        self._can_wait = can_wait

    async def needed(self, spec: ToolSpec, inbound: InboundMessage) -> bool:
        if spec.confirm is not None:
            return True
        if self._policy is None:
            return spec.risk is Risk.DANGEROUS
        scope = inbound.scope
        return await self._policy.required(
            spec.name,
            spec.risk,
            guild_id=scope.guild_id,
            channel_id=scope.channel_id,
            user_id=inbound.user.id,
        )

    async def pick(
        self, prepared: list[Prepared], ask: Prepared | None, turn: Turn, ctx: ToolContext
    ) -> Prepared | None:
        """要使用者核准的呼叫（#269、#279）：一次只問一個，其餘當成錯誤交回模型。

        這個 Session 已經選了「本任務都允許」的工具不用再問。
        """
        pending = [
            p
            for p in prepared
            if p is not ask
            and p.error is None
            and p.spec is not None
            and p.spec.name not in turn.approved
            and await self.needed(p.spec, turn.inbound)
        ]
        if not self._can_wait:
            first, reason = None, "這個工具需要使用者核准，目前不能執行"
        elif ask is not None:
            first, reason = None, "這一步已經在向使用者提問；需要核准的操作請等回答後再呼叫"
        else:
            first = await self._first(pending, ctx)
            reason = "一次只能請使用者核准一個操作，其他的請等這個核准後再呼叫"
        for p in pending:
            if p is not first and p.error is None:
                p.error = reason
        return first

    async def _first(self, pending: list[Prepared], ctx: ToolContext) -> Prepared | None:
        """第一個真的要問的；確認前就知道不能做的（例如時間已經過了）直接交回模型。"""
        for p in pending:
            assert p.spec is not None
            if p.spec.confirm is not None:
                text = await p.spec.confirm(p.args, ctx)
                if text.is_error:
                    p.error = text.content
                    continue
                p.confirm = text.content
            return p
        return None

    async def record_request(self, user_id: int, session_id: str, tool: str) -> None:
        """要求核准也寫進 `audit_log`：逾時沒人按的就是「有要求、沒有決定」（#279）。"""
        log.info("approval_requested", tool=tool)
        if self._audit is None:
            return
        try:
            await self._audit.record(
                user_id, "tool_approval_requested", tool, None, {"session_id": session_id}, None
            )
        except Exception as exc:
            log.error("approval_audit_failed", error=type(exc).__name__)

    async def record_decision(
        self, user_id: int, session_id: str, tool: str, decision: Decision
    ) -> None:
        """核准的決定寫進 `audit_log`。寫不進去只記日誌：決定本身已經是使用者按的。"""
        log.info("approval_decided", tool=tool, decision=decision)
        if self._audit is None:
            return
        try:
            await self._audit.record(
                user_id,
                "tool_approval",
                tool,
                None,
                {"decision": decision, "session_id": session_id},
                None,
            )
        except Exception as exc:
            log.error("approval_audit_failed", error=type(exc).__name__)
