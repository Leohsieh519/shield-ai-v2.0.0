"""`read_attachment`：分段讀取使用者這一回合附上的檔案（docs/12-attachments-and-media.md §2）。

- Agent 先看到附件清單，需要時才讀；每次只回傳一段，省 token 也不撐爆 context。
- 附件是不可信內容，一律包成 `untrusted`（01 §6.3）。
- 讀出的文字和一般訊息一樣要經過輸入審查，審查無法使用時不回傳內容（fail-closed，12 §3.1）。
  擋下與警告都寫入審查事件（`target=input`，#138）。同一回合裡某個附件有一段被擋下後，
  這回合不再讀這個附件（不再審查、不再寫事件），每個附件每回合最多算一次違規。
"""

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from shield_ai.inputs.attachments import Inputs
from shield_ai.inputs.files import CSV
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.session import place_id
from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import (
    ModerationEvent,
    ViolationLog,
    cleared,
    penalty_reply,
    report,
)
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.passages import MAX_FIND_CHARS, PAGE_CHARS, read_part

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

CSV_PREVIEW_ROWS = 20
"""CSV 第一次讀先給欄位名稱與前 20 列（12 §2.2）。"""


class ReadAttachmentArgs(BaseModel):
    id: int = Field(ge=1, description="Attachment number, e.g. 1 for [附件 1]")
    offset: int = Field(
        default=0,
        ge=0,
        description="Character offset to start from; use the value the previous result gives",
    )
    page: int | None = Field(
        default=None,
        ge=1,
        description="PDF page, PowerPoint slide or Excel sheet to start from (ignores offset)",
    )
    find: str = Field(
        default="",
        max_length=MAX_FIND_CHARS,
        description=(
            "What to look for in a long file: key words in its language, with synonyms. "
            "Gives the opening, section titles and matching passages; leave out offset and page"
        ),
    )


def _error(message: str) -> ToolResult:
    return ToolResult(message, is_error=True)


async def _read(
    inputs: Inputs,
    moderator: Moderator | None,
    incognito: Incognito | None,
    violations: ViolationLog | None,
    args: ReadAttachmentArgs,
    ctx: ToolContext,
) -> ToolResult:
    if inputs.blocked(ctx.session_id, args.id):
        return _error(f"附件 {args.id} 的內容不符合使用規範，已停止讀取。")
    file = inputs.get(ctx.session_id, args.id)
    if file is None and not (incognito is not None and ctx.user.id in incognito):
        # 之前回合的附件跟著對話保存（12 §3.1）；無痕期間不讀對話紀錄
        file = await inputs.stored(ctx.user.id, ctx.scope, args.id)
    if file is None:
        return _error(f"沒有附件 {args.id}，或已經超過保存期限。請使用者重新上傳。")
    if file.kind not in ("text", "pdf"):
        return _error(f"附件 {args.id} 讀不到內容：{file.note}。")
    offset = args.offset
    if args.page is not None:
        if not file.pages:
            return _error(f"附件 {args.id} 沒有分頁，不能用 page，請用 offset。")
        if args.page > len(file.pages):
            return _error(f"附件 {args.id} 只讀得到 {len(file.pages)} 頁。")
        offset = file.pages[args.page - 1]
    find = args.find if args.page is None else ""
    preview = offset == 0 and file.media_type == CSV and not find
    size = PAGE_CHARS
    if preview:
        rows = file.text.splitlines(keepends=True)[: CSV_PREVIEW_ROWS + 1]
        size = min(size, sum(map(len, rows)))
    page, note = await read_part(file.text, offset, find, size)
    if offset and not page:
        return _error(f"offset 超過全文長度（共 {len(file.text)} 字）。")
    if moderator is not None:
        try:
            verdict = await moderator.check(page)
        except ModerationUnavailable:
            return _error("內容審查暫時無法使用，現在不能讀取附件。")
        penalty = None
        blocked = verdict.action is Action.BLOCK
        if blocked and await cleared(violations, ctx.user.id, page):
            blocked = False  # 人工標成誤判的同一段內容（#598）
        elif verdict.action is not Action.ALLOW:
            event = ModerationEvent(
                user_id=ctx.user.id,
                guild_id=ctx.scope.guild_id,
                channel_id=place_id(ctx.scope),
                session_id=ctx.session_id,
                target="input",
                verdict=verdict,
                content=page,
            )
            penalty = await report(violations, event)
        if blocked:
            inputs.block(ctx.session_id, args.id)
            refusal = "這段附件內容不符合使用規範，已停止讀取這個附件。"
            if penalty is not None:
                refusal += f"請轉告使用者：{penalty_reply(penalty)}"
            return _error(refusal)
    notes = [file.note] if file.note else []
    if preview:
        notes.append(f"這是欄位名稱與前 {CSV_PREVIEW_ROWS} 列")
    if note:
        notes.append(note)
    if notes:
        page += "\n\n" + "\n".join(f"（{note}。）" for note in notes)
    return ToolResult.untrusted(page, source=f"附件 {args.id}：{file.name}")


def make_read_attachment(
    inputs: Inputs,
    moderator: Moderator | None,
    incognito: Incognito | None = None,
    violations: ViolationLog | None = None,
) -> ToolSpec:
    """`moderator` 是 None 時不審查（只限本機開發，和 Agent 的輸入審查一致）。"""

    async def run(args: ReadAttachmentArgs, ctx: ToolContext) -> ToolResult:
        return await _read(inputs, moderator, incognito, violations, args, ctx)

    return ToolSpec(
        name="read_attachment",
        description=(
            "Read a file or link the user attached ([附件 N] in the message, "
            "earlier turns included)."
        ),
        when_to_use=(
            "the answer needs its content. Long content comes in parts; the result gives the next "
            "offset, or use find to get only the relevant passages. PDF pages start with "
            "〔第 N 頁〕, slides with 〔投影片 N〕, sheets with 〔工作表 N：name〕; "
            "use page to jump. Read only what you need."
        ),
        examples=(ToolExample("「[附件 1] 第 3 頁在講什麼」", {"id": 1, "page": 3}),),
        args_model=ReadAttachmentArgs,
        func=run,
        risk=Risk.NONE,
        flag="tools.read_attachment",
        timeout_s=60,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_read_attachment(deps.inputs, deps.moderator, deps.incognito, deps.violations)
