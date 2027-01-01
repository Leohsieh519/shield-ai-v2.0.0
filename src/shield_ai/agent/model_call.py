"""呼叫一次模型：選模型、排隊與換模型、收完整份回覆、記用量（01 §5.3）。

`loop.py` 決定要送什麼、收到之後怎麼辦（用工具、接著寫、重問、結束）；這裡只負責一次請求。
"""

import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass

import structlog

from shield_ai.agent.billing import Offer, TurnBilling
from shield_ai.agent.events import AgentEvent, ModelOption, Queued, TextDelta, TurnFailed
from shield_ai.agent.inbound import InboundMessage
from shield_ai.agent.turn import Turn
from shield_ai.observability.cost import UsageRecorder
from shield_ai.providers.base import (
    ChatRequest,
    FinishReason,
    ProviderMeta,
    ToolCall,
    ToolCallDelta,
    Usage,
)
from shield_ai.providers.router import Choice, Router

log = structlog.get_logger(__name__)

QUEUE_NOTICE_S = 3.0
"""排隊超過幾秒才顯示在卡片上（#617）：很快就輪到的不用讓畫面閃一下。"""


@dataclass(slots=True)
class _PartialCall:
    id: str = ""
    name: str = ""
    arguments: str = ""
    provider_meta: ProviderMeta | None = None


def _merge(calls: dict[int, _PartialCall], delta: ToolCallDelta) -> None:
    call = calls.setdefault(delta.index, _PartialCall())
    if delta.id:
        call.id = delta.id
    if delta.name:
        call.name = delta.name
    call.arguments += delta.arguments_delta
    if delta.provider_meta is not None:
        call.provider_meta = delta.provider_meta


def add_usage(total: Usage | None, usage: Usage) -> Usage:
    if total is None:
        return usage
    return Usage(
        input_tokens=total.input_tokens + usage.input_tokens,
        output_tokens=total.output_tokens + usage.output_tokens,
        cached_tokens=total.cached_tokens + usage.cached_tokens,
        reasoning_tokens=total.reasoning_tokens + usage.reasoning_tokens,
    )


@dataclass(frozen=True, slots=True)
class ModelReply:
    """一次請求收到的全部內容。"""

    model: Choice | None
    """實際回答的模型（可能是備援）；什麼都沒收到時是 None。"""
    text: str
    reasoning: str | None
    calls: tuple[ToolCall, ...]
    meta: ProviderMeta | None
    usage: Usage | None
    finish: FinishReason | None
    first: float | None
    """送出後幾秒收到第一個字；排隊不算。"""
    seconds: float
    """送出後幾秒收完；排隊不算。"""


class ModelCaller:
    def __init__(
        self,
        router: Router,
        *,
        billing: TurnBilling | None,
        recorder: UsageRecorder | None,
        stopped: Callable[[str], bool],
        live: bool,
    ) -> None:
        """`stopped(session_id)`：使用者是不是已經按了停止。
        `live`：邊收邊送出文字；有輸出審查時是 False，審查通過才由 `TurnCompleted` 一次送出。"""
        self._router = router
        self._billing = billing
        self._recorder = recorder
        self._stopped = stopped
        self._live = live
        self._offers: dict[str, dict[str, Offer]] = {}
        """排隊中的回合現在可以改用的模型（`Choice.key` → 選項，#617）；輪到就清掉。"""
        self._switched: dict[str, Offer] = {}

    async def wanted(self, inbound: InboundMessage) -> tuple[Choice, ...]:
        """原本要用的模型：自訂助理有指定時排第一（#724），再來是使用者平常的。

        只決定順序，等級與點數照樣由 `TurnBilling.choices` 過濾。
        """
        choices = await self._router.choices(inbound.user.id)
        key = inbound.persona.model if inbound.persona is not None else None
        return self._first(key, choices)

    def _first(self, key: str | None, choices: tuple[Choice, ...]) -> tuple[Choice, ...]:
        """`key` 排到最前面；沒有指定、或那個模型現在不能用時照原本的順序。"""
        if key is None or self._billing is None or (picked := self._billing.find(key)) is None:
            return choices
        return (picked, *(c for c in choices if c.key != picked.key))

    async def choices(self, turn: Turn) -> tuple[Choice, ...]:
        """這一步依序要用的模型；正式計費時只留等級與點數允許的（#318）。"""
        choices = await self.wanted(turn.inbound)
        if self._billing is None:
            return choices
        if turn.charge is not None:
            choices = self._billing.choices(turn.charge, choices)
        return self._first(turn.model, choices)

    async def _queued(self, turn: Turn, session_id: str, position: int, current: Choice) -> Queued:
        """排隊的狀態；還沒呼叫過模型的回合附上可以改用的別家模型（#617）。"""
        self._offers.pop(session_id, None)
        if not position or self._billing is None or turn.step or turn.usage is not None:
            return Queued(position)
        try:
            note, offers = await self._billing.offers(turn.charge, turn.inbound, current)
        except Exception as exc:
            # 讀不到點數時只是不能換，繼續排隊
            log.warning("queue_offers_failed", error=type(exc).__name__)
            return Queued(position)
        if not offers:
            return Queued(position)
        self._offers[session_id] = {o.choice.key: o for o in offers}
        options = tuple(ModelOption(o.choice.key, o.choice.name, o.detail) for o in offers)
        return Queued(position, note, options)

    def switch(self, session_id: str, key: str) -> bool:
        """排隊中的回合改用別家模型，下一次回報位置時（1 秒內）生效。"""
        offer = self._offers.get(session_id, {}).get(key)
        if offer is None:
            return False
        self._switched[session_id] = offer
        return True

    def forget(self, session_id: str) -> None:
        """回合結束：清掉排隊的選項。"""
        self._offers.pop(session_id, None)
        self._switched.pop(session_id, None)

    async def call(
        self,
        turn: Turn,
        session_id: str,
        choices: Sequence[Choice],
        request: ChatRequest,
        *,
        blind: Callable[[ChatRequest], Awaitable[ChatRequest]],
        joining: bool,
        show_queue: bool,
    ) -> AsyncIterator[AgentEvent | ModelReply]:
        """送出一次請求；最後吐出 `ModelReply`。

        被停止時改成吐出 `TurnFailed`；排隊時換了模型就直接結束，呼叫端要重新選模型再呼叫一次。
        `joining`：這次的文字要直接接在上一次後面。`blind` 見 `Router.stream`。
        """
        text: list[str] = []
        reasoning: list[str] = []
        partial: dict[int, _PartialCall] = {}
        # 供應商要原樣送回的資料（思考簽章等）：放進 assistant 訊息，只有產生它的適配器會讀
        meta: ProviderMeta | None = None
        step_usage: Usage | None = None
        finish: FinishReason | None = None
        started = time.monotonic()
        used: Choice | None = None
        first: float | None = None
        queued_at: float | None = None
        position = 0  # 卡片上顯示的排隊位置
        switched: Offer | None = None
        async for used, chunk in self._router.stream(choices, request, blind=blind):
            if self._stopped(session_id):
                yield TurnFailed("已停止")
                return
            if chunk.queued is not None:
                started = time.monotonic()  # 排隊不算模型的時間
                queued_at = queued_at or started
                waited = started - queued_at >= QUEUE_NOTICE_S or position
                if show_queue and waited and chunk.queued != position:
                    position = chunk.queued
                    yield await self._queued(turn, session_id, position, used)
                # 輪到時（0）請求還沒送出，這時換也不會多花一次
                if (switched := self._switched.pop(session_id, None)) is not None:
                    break
                continue
            if first is None and (
                chunk.text_delta or chunk.reasoning_delta or chunk.tool_call_delta
            ):
                first = time.monotonic() - started
            if chunk.text_delta:
                if not text and turn.answer and not joining:
                    # 接在前面步驟的文字後面：空一行，標題、清單才會在行首（#371）
                    turn.answer.append("\n\n")
                    if self._live:
                        yield TextDelta("\n\n")
                text.append(chunk.text_delta)
                # 有輸出審查時先不顯示：審查通過才在 TurnCompleted 一次送出（#84 決定 A）
                if self._live:
                    yield TextDelta(chunk.text_delta)
            if chunk.reasoning_delta:
                reasoning.append(chunk.reasoning_delta)
            if chunk.tool_call_delta:
                _merge(partial, chunk.tool_call_delta)
            if chunk.provider_meta is not None:
                meta = chunk.provider_meta
            if chunk.usage:
                step_usage = add_usage(step_usage, chunk.usage)
            if chunk.finish_reason:
                finish = chunk.finish_reason
        if switched is not None and self._billing is not None:
            self._offers.pop(session_id, None)
            await self._billing.switch(turn.charge, turn.inbound.user.id, switched)
            turn.model = switched.choice.key
            log.info("queue_model_switched", model=turn.model)
            if position:
                yield Queued(0)
            return
        yield ModelReply(
            used,
            "".join(text),
            "".join(reasoning) or None,
            tuple(
                ToolCall(c.id, c.name, c.arguments, c.provider_meta)
                for _, c in sorted(partial.items())
            ),
            meta,
            step_usage,
            finish,
            first,
            time.monotonic() - started,
        )

    async def record(self, turn: Turn, session_id: str, reply: ModelReply) -> None:
        if reply.usage is not None and reply.model is not None:
            turn.usage = add_usage(turn.usage, reply.usage)
            # 每次呼叫都記：之後的步驟失敗了，這一步的錢也已經花掉。
            if self._recorder is not None:
                await self._recorder.record(
                    user_id=turn.inbound.user.id,
                    guild_id=turn.inbound.scope.guild_id,
                    session_id=session_id,
                    model=reply.model.model_id,
                    usage=reply.usage,
                    price=reply.model.price,
                    is_peak=reply.model.is_peak,
                    points=turn.charge.take(reply.model) if turn.charge is not None else None,
                )
