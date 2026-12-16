"""`remember`：使用者明確要求時記住一件事（10 §4.1、§6）。共用的規則見 `memory.py`。"""

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore, writes_memory
from shield_ai.memory.store import ANYWHERE, DM_ONLY, MAX_FACTS, MemoryFull, MemoryStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.builtin.memory import EXTERNAL, INCOGNITO, MAX_CONTENT, MEMORY_OFF, profile_of

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps


class RememberArgs(BaseModel):
    content: str = Field(
        min_length=1, max_length=MAX_CONTENT, description="What to remember, one short sentence"
    )
    category: Literal["basic", "preference", "fact"] = Field(
        description="basic: name, city and other basic facts; "
        "preference: likes and dislikes; fact: anything else"
    )
    sensitive: bool = Field(
        description="true for health, politics, religion, sexual orientation, finances and "
        "accounts, exact address, ID numbers, criminal record: only used in DMs"
    )
    replaces: int | None = Field(
        default=None, description="ID of the memory this replaces (e.g. the user moved)"
    )


def make_remember(
    store: MemoryStore,
    incognito: Incognito,
    writes: TurnWrites,
    profiles: ProfileStore | None = None,
) -> ToolSpec:
    """`profiles` 有值時遵守 `/設定` 的記憶開關（10 §3）。"""

    async def remember(args: RememberArgs, ctx: ToolContext) -> ToolResult:
        if ctx.user.id in incognito:
            return ToolResult(INCOGNITO)
        if not writes_memory(await profile_of(profiles, ctx.user.id)):
            return ToolResult(MEMORY_OFF)
        if writes.external(ctx.session_id):
            return ToolResult(EXTERNAL, is_error=True)
        try:
            memory_id = await store.add(
                ctx.user.id,
                args.content,
                category=args.category,
                visibility=DM_ONLY if args.sensitive else ANYWHERE,
                supersedes=args.replaces,
            )
        except MemoryFull:
            return ToolResult(
                f"記憶已達上限 {MAX_FACTS} 條，請使用者先刪除一些不需要的記憶。", is_error=True
            )
        writes.add(ctx.session_id, memory_id)
        scope = "只在私訊中使用" if args.sensitive else "任何地方都可以使用"
        return ToolResult(f"已記住 [#{memory_id}]（{scope}）。")

    return ToolSpec(
        name="remember",
        description="Save something about the user to long-term memory.",
        when_to_use=(
            "the user explicitly asks you to remember something about themself, e.g. 'remember I "
            "don't eat spicy food'."
        ),
        when_not_to_use=(
            "the user did not ask: things useful later (name, city, preferences...) are saved "
            'automatically after the answer, so do not ask the user to say "remember". Other '
            "people's personal data. Reminders (not supported)."
        ),
        examples=(
            ToolExample(
                "「記住我對花生過敏」",
                {"content": "使用者對花生過敏", "category": "fact", "sensitive": True},
            ),
            ToolExample(
                "「我搬到台南了」, and <user_memory> has [#3] 使用者住在高雄",
                {
                    "content": "使用者住在臺南",
                    "category": "basic",
                    "sensitive": False,
                    "replaces": 3,
                },
            ),
        ),
        args_model=RememberArgs,
        func=remember,
        risk=Risk.WRITE,
        flag="tools.remember",
        timeout_s=5,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_remember(deps.memory, deps.incognito, deps.writes, deps.profiles)
