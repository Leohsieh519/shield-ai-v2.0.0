"""`list_tasks`：列出自己的提醒、排程與監看（#586）。共用的規則見 `tasks.py`。"""

from typing import TYPE_CHECKING

from pydantic import BaseModel

from shield_ai.scheduler import FLAG
from shield_ai.storage.scheduled_tasks import ScheduledTaskRepo
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.builtin.tasks import GROUP, KEYWORDS, line

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

EMPTY = "使用者目前沒有提醒、排程或監看。"
HIDDEN = "這裡不是和 bot 的私訊，所以不列出內容；要看內容請使用者到私訊問。"


class ListTasksArgs(BaseModel):
    pass


def make_list_tasks(repo: ScheduledTaskRepo) -> ToolSpec:
    async def list_tasks(args: ListTasksArgs, ctx: ToolContext) -> ToolResult:
        tasks = await repo.owned(ctx.user.id)
        if not tasks:
            return ToolResult(EMPTY)
        private = ctx.scope.bot_dm
        lines = [line(t, private=private) for t in tasks]
        return ToolResult("\n".join(lines if private else [*lines, HIDDEN]))

    return ToolSpec(
        name="list_tasks",
        group=GROUP,
        keywords=KEYWORDS,
        loading="deferred",
        description="List the user's reminders, scheduled tasks and watches with their IDs.",
        when_to_use="the user asks which ones they have, or you need an ID to cancel one.",
        args_model=ListTasksArgs,
        func=list_tasks,
        risk=Risk.NONE,
        flag=FLAG,
        timeout_s=5,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_list_tasks(deps.tasks)
