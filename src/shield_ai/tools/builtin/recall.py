"""`recall`：搜尋使用者的長期記憶（10 §5.3）。共用的規則見 `memory.py`。"""

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore, reads_memory
from shield_ai.memory.retrieval import MAX_ITEMS, context_block, terms, visibilities
from shield_ai.memory.store import MemoryStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.builtin.memory import INCOGNITO, MEMORY_OFF, profile_of

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps


class RecallArgs(BaseModel):
    query: str = Field(min_length=1, max_length=100, description="Keywords, separated by spaces")


def make_recall(
    store: MemoryStore,
    incognito: Incognito,
    writes: TurnWrites,
    profiles: ProfileStore | None = None,
) -> ToolSpec:
    """`profiles` 有值時遵守 `/設定` 的記憶開關（10 §3）。"""

    async def recall(args: RecallArgs, ctx: ToolContext) -> ToolResult:
        if ctx.user.id in incognito:
            return ToolResult(INCOGNITO)
        if not reads_memory(await profile_of(profiles, ctx.user.id), bot_dm=ctx.scope.bot_dm):
            return ToolResult(MEMORY_OFF)
        found = await store.search(
            ctx.user.id,
            terms(args.query),
            visibilities=visibilities(ctx.scope),
            limit=MAX_ITEMS * 2,
        )
        if not found:
            return ToolResult("沒有找到相關的記憶。")
        return ToolResult(context_block(found))

    return ToolSpec(
        name="recall",
        description="Search the user's long-term memory.",
        when_to_use=(
            "the user asks what you remember, or refers to something from before that is not in "
            "<user_memory>, e.g. 'the book I told you about'."
        ),
        when_not_to_use=(
            "basic facts (location, name...): they are always in <user_memory>; if they are not "
            "there, they are unknown."
        ),
        examples=(ToolExample("「我上次跟你說的那本書叫什麼」", {"query": "書"}),),
        args_model=RecallArgs,
        func=recall,
        risk=Risk.NONE,
        flag="tools.recall",
        timeout_s=5,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_recall(deps.memory, deps.incognito, deps.writes, deps.profiles)
