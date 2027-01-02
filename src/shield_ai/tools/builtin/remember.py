"""`remember`：使用者明確要求時記住一件事（10 §4.1、§6）。共用的規則見 `memory.py`。"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from shield_ai.memory.expiry import MAX_DAYS, expires_at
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
    until: date | None = Field(
        default=None,
        description="Last day it is true, YYYY-MM-DD, only for something temporary "
        "(in Taipei this week). Do not also set replaces",
    )


def make_remember(
    store: MemoryStore,
    incognito: Incognito,
    writes: TurnWrites,
    profiles: ProfileStore | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ToolSpec:
    """`profiles` 有值時遵守 `/設定` 的記憶開關（10 §3）。"""

    async def remember(args: RememberArgs, ctx: ToolContext) -> ToolResult:
        if ctx.user.id in incognito:
            return ToolResult(INCOGNITO)
        if not writes_memory(await profile_of(profiles, ctx.user.id)):
            return ToolResult(MEMORY_OFF)
        if writes.external(ctx.session_id):
            return ToolResult(EXTERNAL, is_error=True)
        expires = None
        if args.until is not None:
            expires = expires_at(args.until, clock())
            if expires is None:
                return ToolResult(
                    f"`until` 要在今天之後、{MAX_DAYS} 天以內；長期的事不要填。", is_error=True
                )
        try:
            memory_id = await store.add(
                ctx.user.id,
                args.content,
                category=args.category,
                visibility=DM_ONLY if args.sensitive else ANYWHERE,
                supersedes=args.replaces if expires is None else None,
                expires_at=expires,
            )
        except MemoryFull:
            return ToolResult(
                f"記憶已達上限 {MAX_FACTS} 條，請使用者先刪除一些不需要的記憶。", is_error=True
            )
        writes.add(ctx.session_id, memory_id)
        scope = "只在私訊中使用" if args.sensitive else "任何地方都可以使用"
        kept = "" if args.until is None else f"，只到 {args.until} 為止"
        return ToolResult(f"已記住 [#{memory_id}]（{scope}{kept}）。")

    return ToolSpec(
        name="remember",
        description="Save a fact about the user to long-term memory.",
        when_to_use="the user explicitly asks you to remember something about themself.",
        when_not_to_use=(
            "the user did not ask: useful facts are saved automatically after the answer, so do not"
            ' ask them to say "remember". Other people\'s personal data. Reminders.'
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
