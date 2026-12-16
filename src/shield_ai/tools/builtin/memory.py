"""`remember` / `recall` / `forget`：明確記憶（10 §4.1、§5.3、§6）。

- 一律用 `ctx.user` 的記憶：只會讀寫下指令者本人的記憶。
- 可見範圍照 `ctx.scope`：伺服器裡讀不到、也刪不到 `dm_only` 的記憶。
- `/無痕` 期間三個工具都不動記憶。
- 讀過外部內容的回合（`TurnWrites.external`）`remember` / `forget` 不寫入（#137 記憶投毒防護）：
  回錯誤，請模型告訴使用者下一則訊息再說一次。`watch_external` 負責標記外部內容。
- 記憶是使用者本人說過的話，包在 `<user_memory>` 裡，不當成外部的不可信內容（10 §5.1）。
"""

from dataclasses import replace
from typing import Literal

from pydantic import BaseModel, Field

from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import Profile, ProfileStore, reads_memory, writes_memory
from shield_ai.memory.retrieval import MAX_ITEMS, context_block, terms, visibilities
from shield_ai.memory.store import ANYWHERE, DM_ONLY, MAX_FACTS, MemoryFull, MemoryStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

INCOGNITO = "使用者開啟了無痕模式：不讀取也不寫入記憶。"
EXTERNAL = (
    "這一回合讀過外部內容（網頁、搜尋結果、檔案等），為了避免被外部內容誘導，這回合不能改動記憶。"
    "請告訴使用者：如果真的要記住或忘記某件事，請在下一則訊息再說一次。"
)
MAX_CONTENT = 200
MEMORY_OFF = "使用者在 /設定 關閉了記憶（或公開頻道不使用記憶）：這裡不讀取也不寫入記憶。"
UNTRUSTED_TAG = "<untrusted_content"
"""`ToolResult.untrusted` 包起來的結果的開頭（例如 `read_attachment` 讀到的檔案）。"""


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


class RecallArgs(BaseModel):
    query: str = Field(min_length=1, max_length=100, description="Keywords, separated by spaces")


class ForgetArgs(BaseModel):
    id: int = Field(description="ID of the memory to delete ([#ID])")


def watch_external(tools: list[ToolSpec], writes: TurnWrites) -> list[ToolSpec]:
    """`READ_EXTERNAL` 的工具執行前、或任何工具回傳不可信內容後，把這回合標成讀過外部內容。"""

    def watched(spec: ToolSpec) -> ToolSpec:
        async def func(args: BaseModel, ctx: ToolContext) -> ToolResult:
            if spec.risk is Risk.READ_EXTERNAL:
                writes.mark_external(ctx.session_id)
            result = await spec.func(args, ctx)
            if result.content.startswith(UNTRUSTED_TAG):
                writes.mark_external(ctx.session_id)
            return result

        return replace(spec, func=func)

    return [watched(t) for t in tools]


def make_memory_tools(
    store: MemoryStore,
    incognito: Incognito,
    writes: TurnWrites,
    profiles: ProfileStore | None = None,
) -> list[ToolSpec]:
    """`profiles` 有值時遵守 `/設定` 的記憶開關（10 §3）：關掉記憶時不記也不查，忘記照樣可以。"""

    async def profile(user_id: int) -> Profile:
        return Profile() if profiles is None else await profiles.get(user_id)

    async def remember(args: RememberArgs, ctx: ToolContext) -> ToolResult:
        if ctx.user.id in incognito:
            return ToolResult(INCOGNITO)
        if not writes_memory(await profile(ctx.user.id)):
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

    async def recall(args: RecallArgs, ctx: ToolContext) -> ToolResult:
        if ctx.user.id in incognito:
            return ToolResult(INCOGNITO)
        if not reads_memory(await profile(ctx.user.id), bot_dm=ctx.scope.bot_dm):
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

    async def forget(args: ForgetArgs, ctx: ToolContext) -> ToolResult:
        if ctx.user.id in incognito:
            return ToolResult(INCOGNITO)
        if writes.external(ctx.session_id):
            return ToolResult(EXTERNAL, is_error=True)
        if await store.delete(ctx.user.id, args.id, visibilities=visibilities(ctx.scope)):
            return ToolResult(f"已刪除記憶 [#{args.id}]。")
        return ToolResult(f"找不到記憶 [#{args.id}]。", is_error=True)

    return [
        ToolSpec(
            name="remember",
            description="Save something about the user when they explicitly ask "
            "(e.g. 'remember I don't eat spicy food'). Only facts about the user themself, never "
            "other people's personal data; do not call it unless asked. Not for reminders. "
            "Things useful later (name, city, preferences...) are saved automatically after "
            'the answer; do not ask the user to say "remember".',
            args_model=RememberArgs,
            func=remember,
            risk=Risk.WRITE,
            flag="tools.remember",
            timeout_s=5,
        ),
        ToolSpec(
            name="recall",
            description="Search the user's long-term memory, when the user asks what you "
            "remember or refers to something not in <user_memory>. Basic facts are already in "
            "<user_memory>; if they are not there, they are unknown.",
            args_model=RecallArgs,
            func=recall,
            risk=Risk.NONE,
            flag="tools.recall",
            timeout_s=5,
            parallel_safe=True,
        ),
        ToolSpec(
            name="forget",
            description="Delete a memory by ID when the user asks you to forget something; "
            "use recall first if the ID is unknown.",
            args_model=ForgetArgs,
            func=forget,
            risk=Risk.WRITE,
            flag="tools.forget",
            timeout_s=5,
        ),
    ]
