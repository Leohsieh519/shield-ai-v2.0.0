"""訂閱 `AgentEvent` → 更新回答卡狀態 → 節流編輯（docs/07-interaction-ui.md §4.3、§5）。

- 同一則訊息每 `interval_s`（1.2 秒）最多編輯一次，只在內容真的變了才送出（07 §1 限制 6）。
- 長答案用 `split_text` 切段：第一段在卡片上，其餘補發成接續訊息（07 §5.3）。
- 送出 / 編輯透過 `MessageSink`，測試不需要連 Discord。
- 工具產生的檔案（`FileProduced`）在回答完成時附在最後一則訊息上（07 §5.2）。
"""

import asyncio
import contextlib
import io
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from contextlib import aclosing
from typing import Any, Protocol, cast

import aiohttp
import discord
import structlog
from discord import ui

from shield_ai.adapters.discord.errors import rejected_fields
from shield_ai.adapters.discord.interactions import sources_custom_id
from shield_ai.adapters.discord.memory import memories_custom_id
from shield_ai.adapters.discord.ui.budget import split_text, within_limits
from shield_ai.adapters.discord.ui.cards.answer import (
    MAX_ACTIVITY,
    AnswerState,
    Approving,
    Asking,
    attached,
    render_answer,
    tool_status,
)
from shield_ai.adapters.discord.ui.cards.queue import Queueing, queue_status
from shield_ai.adapters.discord.ui.cards.task_controls import USER_PAUSED
from shield_ai.adapters.discord.ui.theme import THINKING
from shield_ai.agent.events import (
    AgentEvent,
    ApprovalRequested,
    FileProduced,
    PlanUpdated,
    QuestionAsked,
    Queued,
    StateChanged,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCompleted,
    TurnFailed,
)

log = structlog.get_logger(__name__)

EFFORT_LABELS = {"none": "最低", "low": "低", "medium": "中", "high": "高"}
"""footer 的思考強度；送「關」卻還是有思考（模型關不掉）時顯示「最低」。"""


def thinking(event: TurnCompleted) -> str | None:
    """這回合有思考（`reasoning_tokens > 0`）時的 footer 標籤；沒有思考就不顯示（#115）。"""
    if event.usage is None or event.usage.reasoning_tokens <= 0:
        return None
    return EFFORT_LABELS[event.effort] if event.effort else "思考"


EDIT_INTERVAL_S = 1.2
FINAL_RETRY_S = (1.0, 3.0, 5.0)
"""回答結束後的最後一次更新失敗時，隔幾秒再試（之後不會再有定時更新，#435）。"""


class MessageSink(Protocol):
    """`files` 是要上傳的附件。空的時候不能動到訊息上已有的附件（不要傳 `attachments=[]`）。"""

    async def send(
        self, view: ui.LayoutView, *, files: Sequence[discord.File] = (), after: Any = None
    ) -> Any:
        """送出新訊息，回傳之後編輯用的 handle（例如 `discord.Message`）。

        `after` 是長答案的上一則，能回覆它的地方就回覆（#608）。
        """
        ...

    async def edit(
        self, handle: Any, view: ui.LayoutView, *, files: Sequence[discord.File] = ()
    ) -> None: ...


class AnswerRenderer:
    def __init__(
        self,
        sink: MessageSink,
        *,
        stop_id: str | None = None,
        follow_id: str | None = None,
        asker: tuple[str, int] | None = None,
        handles: Sequence[Any] = (),
        answered: str | None = None,
        assistant: str | None = None,
        interval_s: float = EDIT_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`asker` 是 `(session_id, 提問者 id)`，Agent 提問時提問區塊的按鈕要用。

        `handles` 是已經發出的卡片訊息（回答提問後繼續時，原地編輯同一張卡片）。
        `assistant` 是自訂助理的圖示與名稱。
        """
        self.state = AnswerState(
            stop_id=stop_id, follow_id=follow_id, answered=answered, assistant=assistant
        )
        self._asker = asker
        self.sink = sink
        self._interval_s = interval_s
        self._clock = clock
        self._handles: list[Any] = list(handles)
        # None：這則訊息還沒用這個 renderer 畫過，第一次一定要編輯
        self._shown: list[list[dict[str, Any]] | None] = [None] * len(self._handles)
        self._dirty = False
        self._running_tools = 0
        self._lock = asyncio.Lock()

    @property
    def card(self) -> Any:
        """卡片的第一則訊息（還沒送出時是 None）。"""
        return self._handles[0] if self._handles else None

    async def run(self, events: AsyncIterator[AgentEvent]) -> AnswerState:
        """送出卡片並跟著事件更新，直到回合結束；回傳最終狀態。

        卡片被刪除時停止讀取事件並回傳 `deleted=True` 的狀態，呼叫端據此取消 Agent。
        """
        start = self._clock()
        await self._flush()
        ticker = asyncio.create_task(self._tick())
        try:
            # aclosing：提早結束時立刻關閉 Agent 的 generator，不等 GC。
            stream = cast(
                AsyncGenerator[AgentEvent, None], events
            )  # Agent 回傳的是 async generator
            async with aclosing(stream):
                async for event in stream:
                    if self.state.deleted:
                        break
                    self._apply(event)
                    if self.state.plan:
                        # 任務卡的「已 X 秒」跟著每次更新刷新，不為了時間另外編輯訊息
                        self.state.elapsed_s = self._clock() - start
                    self._dirty = True
                    if isinstance(
                        event, TurnCompleted | TurnFailed | QuestionAsked | ApprovalRequested
                    ) or (isinstance(event, StateChanged) and event.state == "paused"):
                        break
        finally:
            # 等進行中的更新送完才取消：補發新訊息到一半被取消會拿不到 handle，
            # 最後一次更新又發一則一樣的
            async with self._lock:
                ticker.cancel()
        self.state.elapsed_s = self._clock() - start
        await self._flush()
        for delay in FINAL_RETRY_S:
            if not self._dirty:
                break
            await asyncio.sleep(delay)
            await self._flush()
        return self.state

    def _apply(self, event: AgentEvent) -> None:
        s = self.state
        match event:
            case TextDelta(text=text):
                s.text += text
                if s.text.strip():
                    s.status = None
            case ToolCallStarted(name=name):
                s.tool_calls += 1
                self._running_tools += 1
                s.status = tool_status(name)
                s.activity = (*s.activity, s.status)[-MAX_ACTIVITY:]
            case ToolCallFinished():
                # 並行工具：全部結束才清掉狀態行。
                self._running_tools = max(0, self._running_tools - 1)
                if self._running_tools == 0:
                    s.status = None if s.text else "💭 整理結果中…"
            case FileProduced(name=name):
                s.files = (*(f for f in s.files if f.name != name), event)
            case PlanUpdated(items=items):
                s.plan = items
            case StateChanged(state="paused"):
                s.paused, s.status = True, USER_PAUSED
            case Queued(position=position):
                s.status = queue_status(position) if position else None if s.text else THINKING
                s.queue = Queueing(event, *self._asker) if event.options and self._asker else None
            case StateChanged(state="limit"):
                s.limit = True
            case TurnCompleted(
                text=text, model=model, fallback_from=fallback, new_conversation=new
            ):
                s.text = text or s.text
                s.done, s.status, s.model, s.fallback_from = True, None, model, fallback
                s.new_conversation, s.notice = new, event.notice
                s.sources = event.sources
                if event.sources_id is not None:
                    s.sources_id = sources_custom_id(event.sources_id)
                if event.memories and self._asker is not None:
                    s.memories_id = memories_custom_id(self._asker[1], event.memories)
                s.thinking = thinking(event)
            case TurnFailed(message=message):
                s.error, s.status = message, None
            case QuestionAsked():
                s.status = None
                if self._asker is not None:
                    session_id, owner_id = self._asker
                    s.asking = Asking(event, session_id, owner_id)
                else:
                    s.error = "需要回答問題，但這裡沒辦法顯示提問卡"
            case ApprovalRequested():
                s.status = None
                if self._asker is not None:
                    s.approving = Approving(event, self._asker[0])
                else:
                    s.error = "需要你的核准，但這裡沒辦法顯示核准卡"

    @contextlib.asynccontextmanager
    async def locked(self) -> AsyncIterator[None]:
        """暫停更新卡片（例如轉私訊時，`InteractionSink.hand_off`）。"""
        async with self._lock:
            yield

    async def _tick(self) -> None:
        while not self.state.deleted:
            await asyncio.sleep(self._interval_s)
            if self._dirty:
                await self._flush()

    async def _flush(self) -> None:
        async with self._lock:
            if self.state.deleted:
                return
            self._dirty = False
            try:
                await self._send_parts()
            except discord.NotFound:
                # 使用者刪掉了卡片：不再更新，run() 會停止讀取事件。
                self.state.deleted = True
            except discord.HTTPException as exc:
                # 暫時性錯誤：下一次 tick 再試。
                log.warning("更新回答卡失敗", status=exc.status, fields=rejected_fields(exc))
                self._dirty = True
            except (aiohttp.ClientError, OSError) as exc:
                # 連線中斷：discord.py 不會包成 HTTPException
                log.warning("更新回答卡失敗", error=type(exc).__name__)
                self._dirty = True

    async def _send_parts(self) -> None:
        parts = split_text(self.state.text) if self.state.text else [""]
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            view = render_answer(self.state, part, first=i == 0, last=last)
            if not within_limits(view):
                log.warning("卡片超過元件或字數上限", part_index=i)
            shown: list[dict[str, Any]] = view.to_components()  # type: ignore[no-untyped-call]
            # 檔案元件只在回答完成時出現一次（最後一次更新），上傳也只發生在那一次
            files = self._uploads() if last else []
            if i >= len(self._handles):
                above = self._handles[-1] if self._handles else None
                self._handles.append(await self.sink.send(view, files=files, after=above))
                self._shown.append(shown)
            elif shown != self._shown[i]:
                await self.sink.edit(self._handles[i], view, files=files)
                self._shown[i] = shown

    def _uploads(self) -> list[discord.File]:
        # 每次都建新的 discord.File：送出後它會被關閉，不能重複使用
        return [
            discord.File(io.BytesIO(f.data), filename=f.name)
            for f in attached(self.state)
            if f.data is not None
        ]
