"""`forget`：依 ID 刪除一條記憶（10 §6）。共用的規則見 `memory.py`。"""

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from shield_ai.memory.incognito import Incognito
from shield_ai.memory.retrieval import visibilities
from shield_ai.memory.store import MemoryStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.builtin.memory import EXTERNAL, INCOGNITO

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps


class ForgetArgs(BaseModel):
    id: int = Field(description="ID of the memory to delete ([#ID])")


def make_forget(
    store: MemoryStore,
    incognito: Incognito,
    writes: TurnWrites,
) -> ToolSpec:
    """關掉記憶時照樣可以忘記（10 §3），所以不看 `/設定`。"""

    async def forget(args: ForgetArgs, ctx: ToolContext) -> ToolResult:
        if ctx.user.id in incognito:
            return ToolResult(INCOGNITO)
        if writes.external(ctx.session_id):
            return ToolResult(EXTERNAL, is_error=True)
        if await store.delete(ctx.user.id, args.id, visibilities=visibilities(ctx.scope)):
            return ToolResult(f"已刪除記憶 [#{args.id}]。")
        return ToolResult(f"找不到記憶 [#{args.id}]。", is_error=True)

    return ToolSpec(
        name="forget",
        group="memory",
        keywords=("記憶", "忘記", "忘掉", "刪除", "刪掉", "不要記", "forget", "delete", "memory"),
        loading="deferred",
        description="Delete a memory by ID.",
        when_to_use="the user asks you to forget something; use recall first if the ID is unknown.",
        examples=(
            ToolExample(
                "「忘掉我住高雄這件事」, and <user_memory> has [#5] 使用者住在高雄", {"id": 5}
            ),
        ),
        args_model=ForgetArgs,
        func=forget,
        risk=Risk.WRITE,
        flag="tools.forget",
        timeout_s=5,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_forget(deps.memory, deps.incognito, deps.writes)
