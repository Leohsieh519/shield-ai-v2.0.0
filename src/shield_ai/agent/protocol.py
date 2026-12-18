"""Agent 對 UI 的控制入口（docs/01-architecture.md §5.1）。

UI 層只透過這些方法操作 Agent，不直接碰 Agent 的內部狀態。
`pause` / `approve` 是 P3-2 / P3-4（#253）。
"""

from collections.abc import AsyncIterator, Mapping
from typing import Protocol

from shield_ai.agent.events import AgentEvent
from shield_ai.agent.inbound import InboundMessage

Answers = Mapping[str, str | bool]
"""題目 id → 答案：`single` / `text` 是文字，`confirm` 是 `bool`。"""


class Agent(Protocol):
    def run_turn(self, inbound: InboundMessage, *, session_id: str) -> AsyncIterator[AgentEvent]:
        """執行一次 Session，邊做邊吐事件。

        `session_id` 由呼叫端產生：卡片在第一個事件之前就要有「取消」按鈕，
        按鈕的 custom_id 需要它。串流在 `TurnCompleted`、`TurnFailed` 或 `QuestionAsked` 後結束。
        """
        ...

    def resume(self, session_id: str, answers: Answers) -> AsyncIterator[AgentEvent]:
        """回答 `QuestionAsked` 後從斷點繼續；bot 重啟後也能呼叫。"""
        ...

    def proceed(self, session_id: str) -> AsyncIterator[AgentEvent]:
        """bot 重啟後暫停的 Session，從最後存的那一步繼續（#255）。"""
        ...

    async def cancel(self, session_id: str) -> None:
        """取消執行中、等待回答或暫停的 Session。"""
        ...
