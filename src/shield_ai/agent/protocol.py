"""Agent 對 UI 的控制入口（docs/01-architecture.md §5.1）。

UI 層只透過這些方法操作 Agent，不直接碰 Agent 的內部狀態。
`approve` 是 P3-4（#253、#269）。
"""

from collections.abc import AsyncIterator, Mapping
from typing import Literal, Protocol

from shield_ai.agent.events import AgentEvent
from shield_ai.agent.inbound import InboundMessage

Answers = Mapping[str, str | bool]
"""題目 id → 答案：`confirm` 是 `bool`，其他題型都是文字（`multi` 與 Discord 對象的
多個答案由 UI 組成一段文字，例如「A、B」「名稱 <@id>」）。"""

Decision = Literal["once", "session", "deny"]
"""核准卡的決定：允許一次、這個任務裡同一個工具都允許、拒絕（07 §7）。"""


class Agent(Protocol):
    def run_turn(self, inbound: InboundMessage, *, session_id: str) -> AsyncIterator[AgentEvent]:
        """執行一次 Session，邊做邊吐事件。

        `session_id` 由呼叫端產生：卡片在第一個事件之前就要有「取消」按鈕，
        按鈕的 custom_id 需要它。串流在 `TurnCompleted`、`TurnFailed`、`QuestionAsked`
        或 `ApprovalRequested` 後結束。
        """
        ...

    def resume(self, session_id: str, answers: Answers) -> AsyncIterator[AgentEvent]:
        """回答 `QuestionAsked` 後從斷點繼續；bot 重啟後也能呼叫。"""
        ...

    async def pause(self, session_id: str) -> None:
        """執行中的回合做完這一步後暫停，送出 `StateChanged("paused")`（#259）。"""
        ...

    def proceed(
        self, session_id: str, *, instruction: str | None = None
    ) -> AsyncIterator[AgentEvent]:
        """暫停的 Session（使用者暫停或 bot 重啟）從最後存的那一步繼續（#255、#259）。

        `instruction` 是使用者的補充指示，當成新的使用者訊息接在後面。
        """
        ...

    def approve(
        self, session_id: str, call_id: str, decision: Decision
    ) -> AsyncIterator[AgentEvent]:
        """回應 `ApprovalRequested` 後從斷點繼續；bot 重啟後也能呼叫。

        只有觸發者本人能決定（#269），由 UI 層在呼叫前檢查。
        """
        ...

    async def switch_model(self, session_id: str, key: str) -> bool:
        """排隊中的回合改用 `Queued.options` 裡的模型，只換這一次（#617）。

        已經輪到、不在排隊，或不是剛才提供的選項時回傳 False。只有提問者能換，由 UI 層檢查。
        """
        ...

    async def cancel(self, session_id: str) -> None:
        """取消執行中、等待回答、等待核准或暫停的 Session。"""
        ...
