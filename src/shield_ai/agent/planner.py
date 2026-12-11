"""計畫（Planner）：`plan` 工具與每個 session 目前的計畫（docs/01-architecture.md §5.5）。

- 模型每次傳**完整清單**；`AgentLoop` 在 `plan` 成功後送出 `PlanUpdated`，卡片即時更新。
- 有計畫時，`AgentLoop` 在每一步請求的尾端附上目前計畫（todo 複誦），讓長任務不偏離目標。
- 只存在記憶體，回合結束時清掉（Session 持久化是 Phase 3）。
"""

from typing import Literal

from pydantic import BaseModel, Field

from shield_ai.agent.events import PlanItem
from shield_ai.providers.base import Message
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

PLAN_TOOL = "plan"

_ICONS = {"done": "[x]", "in_progress": "[>]", "pending": "[ ]"}


class PlanStep(BaseModel):
    text: str = Field(min_length=1, max_length=80, description="這一步要做什麼，一句話")
    status: Literal["pending", "in_progress", "done"] = Field(
        description="pending = 還沒開始、in_progress = 正在做、done = 完成"
    )


class PlanArgs(BaseModel):
    steps: list[PlanStep] = Field(
        min_length=1, max_length=20, description="完整的計畫清單（每次都傳全部步驟，不是差異）"
    )


def _lines(items: tuple[PlanItem, ...]) -> str:
    return "\n".join(f"{_ICONS[item.status]} {item.text}" for item in items)


class Planner:
    def __init__(self) -> None:
        self._plans: dict[str, tuple[PlanItem, ...]] = {}

    def get(self, session_id: str) -> tuple[PlanItem, ...]:
        return self._plans.get(session_id, ())

    def restore(self, session_id: str, items: tuple[PlanItem, ...]) -> None:
        """`resume` 時放回暫停前的計畫。"""
        if items:
            self._plans[session_id] = items

    def clear(self, session_id: str) -> None:
        self._plans.pop(session_id, None)

    def recitation(self, session_id: str) -> Message | None:
        """附在請求尾端的目前計畫；沒有計畫時是 None。"""
        items = self.get(session_id)
        if not items:
            return None
        return Message("system", f"目前的計畫（完成一步就用 plan 更新狀態）：\n{_lines(items)}")

    def tool(self) -> ToolSpec:
        async def run(args: PlanArgs, ctx: ToolContext) -> ToolResult:
            items = tuple(PlanItem(step.text, step.status) for step in args.steps)
            self._plans[ctx.session_id] = items
            done = sum(item.status == "done" for item in items)
            return ToolResult(f"計畫已更新（{done} / {len(items)} 完成）")

        return ToolSpec(
            name=PLAN_TOOL,
            description=(
                "建立或更新這次任務的計畫清單，使用者會在卡片上看到進度。"
                "需要 3 個以上步驟的任務先列計畫；每開始或完成一步就更新一次，"
                "每次都傳完整清單。簡單的問題不需要計畫。"
            ),
            args_model=PlanArgs,
            func=run,
            risk=Risk.NONE,
            cost_weight=0,  # 只是更新進度卡，不算工具使用次數
            timeout_s=5,
        )
