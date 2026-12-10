"""`remember` / `recall` / `forget`：明確記憶（10 §4.1、§5.3、§6）。

- 一律用 `ctx.user` 的記憶：只會讀寫下指令者本人的記憶。
- 可見範圍照 `ctx.scope`：伺服器裡讀不到、也刪不到 `dm_only` 的記憶。
- `/無痕` 期間三個工具都不動記憶。
- 記憶是使用者本人說過的話，包在 `<user_memory>` 裡，不當成外部的不可信內容（10 §5.1）。
"""

from typing import Literal

from pydantic import BaseModel, Field

from shield_ai.memory.incognito import Incognito
from shield_ai.memory.retrieval import MAX_ITEMS, context_block, terms, visibilities
from shield_ai.memory.store import ANYWHERE, DM_ONLY, MAX_FACTS, MemoryFull, MemoryStore
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

INCOGNITO = "使用者開啟了無痕模式：不讀取也不寫入記憶。"
MAX_CONTENT = 200


class RememberArgs(BaseModel):
    content: str = Field(min_length=1, max_length=MAX_CONTENT, description="要記住的事，簡短一句")
    category: Literal["basic", "preference", "fact"] = Field(
        description="basic：稱呼、所在城市等基本資料；preference：偏好；fact：其他事實"
    )
    sensitive: bool = Field(
        description="健康與醫療、政治立場、宗教、性傾向、財務狀況與帳號、精確住址、"
        "身分證件號碼、犯罪紀錄時為 true：只在私訊中使用"
    )
    replaces: int | None = Field(
        default=None, description="取代舊記憶時填它的編號（例如搬家了，取代舊的住處）"
    )


class RecallArgs(BaseModel):
    query: str = Field(min_length=1, max_length=100, description="關鍵詞，多個用空白分開")


class ForgetArgs(BaseModel):
    id: int = Field(description="要刪除的記憶編號（[#編號]）")


def make_memory_tools(store: MemoryStore, incognito: Incognito) -> list[ToolSpec]:
    async def remember(args: RememberArgs, ctx: ToolContext) -> ToolResult:
        if ctx.user.id in incognito:
            return ToolResult(INCOGNITO)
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
        scope = "只在私訊中使用" if args.sensitive else "任何地方都可以使用"
        return ToolResult(f"已記住 [#{memory_id}]（{scope}）。")

    async def recall(args: RecallArgs, ctx: ToolContext) -> ToolResult:
        if ctx.user.id in incognito:
            return ToolResult(INCOGNITO)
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
        if await store.delete(ctx.user.id, args.id, visibilities=visibilities(ctx.scope)):
            return ToolResult(f"已刪除記憶 [#{args.id}]。")
        return ToolResult(f"找不到記憶 [#{args.id}]。", is_error=True)

    return [
        ToolSpec(
            name="remember",
            description="使用者明確要求記住某件關於他自己的事時呼叫（例如「記住我不吃辣」）。"
            "只記使用者本人的事，不要記其他人的個人資料；使用者沒有要求時不要呼叫。",
            args_model=RememberArgs,
            func=remember,
            risk=Risk.WRITE,
            flag="tools.remember",
            timeout_s=5,
        ),
        ToolSpec(
            name="recall",
            description="搜尋使用者的長期記憶。"
            "回答需要使用者的背景資訊、而 <user_memory> 裡沒有時使用。",
            args_model=RecallArgs,
            func=recall,
            risk=Risk.NONE,
            flag="tools.recall",
            timeout_s=5,
            parallel_safe=True,
        ),
        ToolSpec(
            name="forget",
            description="使用者要求忘記某件事時，依編號刪除那條記憶；不知道編號時先用 recall 找。",
            args_model=ForgetArgs,
            func=forget,
            risk=Risk.WRITE,
            flag="tools.forget",
            timeout_s=5,
        ),
    ]
