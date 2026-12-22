"""`ask_user`：Agent 向使用者提問，回合暫停到使用者回答（docs/07-interaction-ui.md §6）。

這個工具不會真的被執行：`AgentLoop` 看到它就把狀態存進 DB、送出 `QuestionAsked` 並停下來；
使用者回答後由 `AgentLoop.resume` 把答案當成它的工具結果繼續。

題型：`single`、`multi`、`confirm`、`text`、`form`、`file`、`user`、`channel`、`role`
（07 §6.1）。`file` 上傳的檔案和一般附件走同一條路，答案是附件清單（#265）。
"""

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from shield_ai.agent.events import FormField, Option, Question, QuestionAsked, QuestionKind
from shield_ai.inputs.files import MAX_FILES
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

ASK_USER = "ask_user"

ASK_RULES = (
    "需要使用者決定時可以用 ask_user 提問，但要節制：\n"
    "- 該問：需求有多種合理解讀而且會大幅改變結果；要做不可逆的動作；缺少必要資訊。\n"
    "- 不該問：能從上下文推斷的事；有合理預設值的事（直接用預設，並在回答中說明）；已經問過的事。\n"
    "- 簡單的問答盡量不問，直接給出最合理的答案。"
)
"""寫進 system prompt 的規則（07 §6.4）。"""

CHOICE_KINDS = ("single", "multi")
"""從 `options` 選的題型。"""
ALONE_KINDS = ("form", "file")
"""要單獨問的題型（各自占一個 Modal）。"""
MAX_CHOICES = 25
"""Discord 下拉選單最多幾個選項，「其他…」也算一個。"""


class OptionArgs(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=100)
    recommended: bool = False


class FormFieldArgs(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    label: str = Field(min_length=1, max_length=45)
    kind: Literal["text", "select", "checkbox"] = Field(
        default="text",
        description="text = free text, select = pick one option, checkbox = yes / no",
    )
    options: list[str] = Field(default_factory=list, max_length=25, description="select only")
    required: bool = True
    placeholder: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def _check_options(self) -> "FormFieldArgs":
        if self.kind == "select" and len(self.options) < 2:
            raise ValueError("select 欄位至少要有 2 個選項")
        if self.kind != "select" and self.options:
            raise ValueError("只有 select 欄位可以有 options")
        if any(not 1 <= len(o) <= 100 for o in self.options):
            raise ValueError("選項要 1 到 100 字")
        return self


class QuestionArgs(BaseModel):
    id: str = Field(min_length=1, max_length=40, description="Question ID; answers refer to it")
    prompt: str = Field(min_length=1, max_length=300)
    kind: QuestionKind = Field(
        description=(
            "single = pick one option, multi = pick several options, confirm = yes / no, "
            "text = free text, form = several fields in one form (must be asked alone), "
            "file = ask the user to upload files (must be asked alone), "
            "user / channel / role = pick Discord members / channels / roles"
        )
    )
    options: list[OptionArgs] = Field(default_factory=list, max_length=MAX_CHOICES)
    allow_other: bool = Field(
        default=True, description="single / multi: also offer 'Other' with free text"
    )
    min_values: int = Field(default=1, ge=1, le=25, description="multi / user / channel / role")
    max_values: int = Field(default=1, ge=1, le=25, description="multi / user / channel / role")
    fields: list[FormFieldArgs] = Field(default_factory=list, max_length=5, description="form only")

    @model_validator(mode="after")
    def _check_options(self) -> "QuestionArgs":
        if self.kind in CHOICE_KINDS:
            if len(self.options) < 2:
                raise ValueError(f"{self.kind} 至少要有 2 個選項")
        elif self.options:
            raise ValueError("只有 single、multi 可以有 options")
        if self.kind == "form":
            if not self.fields:
                raise ValueError("form 至少要有 1 個欄位")
            if len({f.id for f in self.fields}) != len(self.fields):
                raise ValueError("欄位 id 不能重複")
        elif self.fields:
            raise ValueError("只有 form 可以有 fields")
        if self.min_values > self.max_values:
            raise ValueError("min_values 不能大於 max_values")
        if self.kind == "multi" and self.max_values > len(self.options):
            raise ValueError("max_values 不能超過選項數")
        if self.kind == "file" and self.max_values > MAX_FILES:
            raise ValueError(f"file 一次最多 {MAX_FILES} 個檔案")
        return self


class AskUserArgs(BaseModel):
    questions: list[QuestionArgs] = Field(min_length=1, max_length=4)
    reason: str | None = Field(
        default=None, max_length=200, description="Why you ask (shown to the user)"
    )

    @model_validator(mode="after")
    def _unique_ids(self) -> "AskUserArgs":
        if len({q.id for q in self.questions}) != len(self.questions):
            raise ValueError("題目 id 不能重複")
        # form、file 自己就占一個 Modal，不能和其他題目一起問
        if len(self.questions) > 1 and any(q.kind in ALONE_KINDS for q in self.questions):
            raise ValueError("form、file 要單獨問，其他題目請另外呼叫 ask_user")
        return self


def to_event(args: AskUserArgs) -> QuestionAsked:
    return QuestionAsked(
        questions=tuple(
            Question(
                q.id,
                q.prompt,
                q.kind,
                tuple(Option(o.label, o.description, o.recommended) for o in q.options),
                # 選項已經排滿時不放「其他…」，不然最後一個選項會被擠掉
                q.allow_other and len(q.options) < MAX_CHOICES,
                q.min_values,
                q.max_values,
                tuple(
                    FormField(f.id, f.label, f.kind, tuple(f.options), f.required, f.placeholder)
                    for f in q.fields
                ),
            )
            for q in args.questions
        ),
        reason=args.reason,
    )


def format_answers(questions: tuple[Question, ...], answers: Mapping[str, str | bool]) -> str:
    """使用者的回答 → `ask_user` 的工具結果。"""
    lines = []
    for q in questions:
        answer = answers.get(q.id)
        if answer is None or answer == "":
            shown = "（沒有回答）"
        elif isinstance(answer, bool):
            shown = "是" if answer else "否"
        else:
            shown = answer
        lines.append(f"- {q.prompt}\n  回答：{shown}")
    return "使用者的回答：\n" + "\n".join(lines)


def ask_user_tool() -> ToolSpec:
    async def run(args: AskUserArgs, ctx: ToolContext) -> ToolResult:
        # 由 AgentLoop 攔截處理，不會走到這裡
        return ToolResult("ask_user 只能由主迴圈處理", is_error=True)

    return ToolSpec(
        name=ASK_USER,
        description=(
            "Ask the user and wait for the answer (up to 4 questions). Kinds: single (pick one), "
            "multi (pick several), confirm (yes / no), text (free text), form (up to 5 fields "
            "filled in one form; ask it alone), file (the user uploads files; ask it alone), "
            "user / channel / role "
            "(pick Discord members, channels or roles; the answer includes their IDs). "
            "Mark a sensible default as recommended. Use only when really needed."
        ),
        args_model=AskUserArgs,
        func=run,
        risk=Risk.NONE,
        cost_weight=0,  # 向使用者提問，不算工具使用次數
    )
