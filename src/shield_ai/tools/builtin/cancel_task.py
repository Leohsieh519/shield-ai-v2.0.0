"""`cancel_task`：依編號取消自己的提醒、排程或監看（#586）。共用的規則見 `tasks.py`。

讀過外部內容的回合不能取消，和 `forget` 一樣：避免網頁或檔案裡的文字刪掉使用者的任務。
"""

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from shield_ai.memory.writes import TurnWrites
from shield_ai.scheduler import FLAG
from shield_ai.storage.scheduled_tasks import ScheduledTaskRepo
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.builtin.tasks import GROUP, KEYWORDS

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

EXTERNAL = (
    "這一回合讀過外部內容，為了避免被外部內容誘導，不能取消提醒、排程或監看。"
    "請告訴使用者：真的要取消的話，請在下一則訊息再說一次。"
)


class CancelTaskArgs(BaseModel):
    id: int = Field(description="ID of the task to cancel ([#ID])")


def make_cancel_task(repo: ScheduledTaskRepo, writes: TurnWrites) -> ToolSpec:
    async def cancel_task(args: CancelTaskArgs, ctx: ToolContext) -> ToolResult:
        if writes.external(ctx.session_id):
            return ToolResult(EXTERNAL, is_error=True)
        if await repo.delete(ctx.user.id, args.id):
            return ToolResult(f"已取消 [#{args.id}]。")
        return ToolResult(f"找不到 [#{args.id}]。", is_error=True)

    return ToolSpec(
        name="cancel_task",
        group=GROUP,
        keywords=KEYWORDS,
        loading="deferred",
        description="Cancel one of the user's reminders, scheduled tasks or watches by ID.",
        when_to_use="the user asks to cancel one of them; use list_tasks first to find the ID.",
        examples=(ToolExample("「不用提醒我繳電話費了」, and list_tasks shows [#3]", {"id": 3}),),
        args_model=CancelTaskArgs,
        func=cancel_task,
        risk=Risk.WRITE,
        flag=FLAG,
        timeout_s=5,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_cancel_task(deps.tasks, deps.writes)
