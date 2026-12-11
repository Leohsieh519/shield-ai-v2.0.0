"""`ask_user`：Agent 向使用者提問，回合暫停到使用者回答（docs/07-interaction-ui.md §6）。

這個工具不會真的被執行：`AgentLoop` 看到它就把狀態存進 DB、送出 `QuestionAsked` 並停下來；
使用者回答後由 `AgentLoop.resume` 把答案當成它的工具結果繼續。

P1 只有 `single`、`confirm`、`text` 三種題型（07 §6.1，其他題型是 P3）。
"""

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from shield_ai.agent.events import Option, Question, QuestionAsked
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

ASK_USER = "ask_user"

ASK_RULES = (
    "需要使用者決定時可以用 ask_user 提問，但要節制：\n"
    "- 該問：需求有多種合理解讀而且會大幅改變結果；要做不可逆的動作；缺少必要資訊。\n"
    "- 不該問：能從上下文推斷的事；有合理預設值的事（直接用預設，並在回答中說明）；已經問過的事。\n"
    "- 簡單的問答盡量不問，直接給出最合理的答案。"
)
"""寫進 system prompt 的規則（07 §6.4）。"""


class OptionArgs(BaseModel):
    label: str = Field(min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=100)
    recommended: bool = False


class QuestionArgs(BaseModel):
    id: str = Field(min_length=1, max_length=40, description="題目代號，回答會用它對應")
    prompt: str = Field(min_length=1, max_length=300)
    kind: Literal["single", "confirm", "text"] = Field(
        description="single = 從選項選一個、confirm = 是 / 否、text = 自由輸入"
    )
    options: list[OptionArgs] = Field(default_factory=list, max_length=25)
    allow_other: bool = Field(default=True, description="single 是否可以選「其他」自己輸入")

    @model_validator(mode="after")
    def _check_options(self) -> "QuestionArgs":
        if self.kind == "single" and len(self.options) < 2:
            raise ValueError("single 至少要有 2 個選項")
        if self.kind != "single" and self.options:
            raise ValueError("只有 single 可以有 options")
        return self


class AskUserArgs(BaseModel):
    questions: list[QuestionArgs] = Field(min_length=1, max_length=4)
    reason: str | None = Field(default=None, max_length=200, description="為什麼要問（給使用者看）")

    @model_validator(mode="after")
    def _unique_ids(self) -> "AskUserArgs":
        if len({q.id for q in self.questions}) != len(self.questions):
            raise ValueError("題目 id 不能重複")
        return self


def to_event(args: AskUserArgs) -> QuestionAsked:
    return QuestionAsked(
        questions=tuple(
            Question(
                q.id,
                q.prompt,
                q.kind,
                tuple(Option(o.label, o.description, o.recommended) for o in q.options),
                q.allow_other,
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
            "向使用者提問並等待回答（最多 4 題）。題型：single（選一個）、confirm（是 / 否）、"
            "text（自由輸入）。有合理預設值時，把它標成 recommended。只在真的需要時使用。"
        ),
        args_model=AskUserArgs,
        func=run,
        risk=Risk.NONE,
        cost_weight=0,  # 向使用者提問，不算工具使用次數
    )
