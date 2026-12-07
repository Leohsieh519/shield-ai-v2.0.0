"""提問區塊（docs/07-interaction-ui.md §6.2、§6.3）：嵌在回答卡同一則訊息裡的紫色 Container。

純函式，不做 I/O。

- **只有一題**：直接在卡片上回答，選了就送出（`single` 用按鈕或下拉選單、`confirm` 兩顆按鈕、
  `text` 和「其他…」開 Modal）。
- **好幾題**：卡片列出題目，「📝 回答」開一個 Modal 一次填完（07 §6.2：Modal 可以放
  Select、Radio Group、TextInput）。不用在記憶體保存「選到一半」的狀態，bot 重啟後照樣能回答。

按鈕的 `custom_id` 是 `sa:1:ask:{session_id}:{提問者 id}_{題號}_{選擇}`，
handler 只靠它判斷是誰、哪一題、選了什麼。
"""

from collections.abc import Mapping
from dataclasses import dataclass

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.agent.events import Question

ASK = "ask"
MAX_BUTTON_CHOICES = 5
"""`single` 的選項（含「其他…」）放得進一排按鈕時用按鈕，否則用下拉選單。"""
MAX_SELECT_OPTIONS = 25
LABEL_CHARS = 80

OTHER = "other"
"""「其他…」：開 Modal 自己輸入。"""
YES, NO = "yes", "no"
TEXT = "text"
"""`text` 題型：開 Modal 輸入。"""
SELECT = "sel"
"""下拉選單；選到的值在 interaction 的 values 裡。"""
FORM = "form"
"""好幾題時的「📝 回答」：開 Modal 一次填完。"""
RECOMMENDED = "rec"
"""「⏭ 用推薦值」。"""

Answer = str | bool
"""`single` / `text` 是文字，`confirm` 是 `bool`（同 `agent.protocol.Answers`）。"""


@dataclass(frozen=True, slots=True)
class Choice:
    """解碼後的 `custom_id` 參數。"""

    owner_id: int
    question: int
    """題號（從 0 開始）；不屬於某一題的按鈕是 -1。"""
    choice: str


def choice_id(session_id: str, owner_id: int, question: int, choice: str) -> str:
    return ids.encode(ASK, session_id, f"{owner_id}_{question}_{choice}")


def parse_choice(param: str) -> Choice | None:
    parts = param.split("_")
    if len(parts) != 3:
        return None
    owner, question, choice = parts
    try:
        return Choice(int(owner), int(question), choice)
    except ValueError:
        return None


def recommended(question: Question) -> Answer | None:
    """這一題的推薦值；`confirm` 預設「確定」，`text` 沒有推薦值。"""
    if question.kind == "confirm":
        return True
    if question.kind == "single":
        for option in question.options:
            if option.recommended:
                return option.label
    return None


def recommended_answers(questions: tuple[Question, ...]) -> dict[str, Answer]:
    return {q.id: a for q in questions if (a := recommended(q)) is not None}


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def summarize(questions: tuple[Question, ...], answers: Mapping[str, Answer]) -> str:
    """回答後收成一行紀錄（07 §6.3）。"""
    parts = []
    for q in questions:
        answer = answers.get(q.id)
        if answer is None or answer == "":
            shown = "—"
        elif isinstance(answer, bool):
            shown = "是" if answer else "否"
        else:
            shown = _clip(answer, 40)
        parts.append(f"{_clip(q.prompt, 20)}：{shown}")
    return "✔ " + " ・ ".join(parts)


def option_label(label: str, is_recommended: bool) -> str:
    return f"{label}（推薦）" if is_recommended else label


def _button(
    label: str, custom_id: str, style: discord.ButtonStyle = discord.ButtonStyle.secondary
) -> ui.Button[ui.LayoutView]:
    return ui.Button(style=style, label=_clip(label, LABEL_CHARS), custom_id=custom_id)


def _choices_text(question: Question) -> str:
    if question.kind == "confirm":
        return "-# 是 / 否"
    if question.kind == "text":
        return "-# 自由輸入"
    labels = [option_label(o.label, o.recommended) for o in question.options]
    if question.allow_other:
        labels.append("其他")
    return "-# " + _clip(" / ".join(labels), 300)


def select_options(question: Question) -> list[discord.SelectOption]:
    """下拉選單的選項：值是選項序號，「其他…」是 `OTHER`。"""
    limit = MAX_SELECT_OPTIONS - question.allow_other
    options = [
        discord.SelectOption(
            label=_clip(option_label(o.label, o.recommended), 100),
            value=str(i),
            description=_clip(o.description, 100) if o.description else None,
        )
        for i, o in enumerate(question.options[:limit])
    ]
    if question.allow_other:
        options.append(discord.SelectOption(label="其他…", value=OTHER))
    return options


def _single_controls(
    session_id: str, owner_id: int, question: Question
) -> ui.ActionRow[ui.LayoutView]:
    def cid(choice: str) -> str:
        return choice_id(session_id, owner_id, 0, choice)

    if question.kind == "confirm":
        return ui.ActionRow(
            _button("✅ 確定", cid(YES), discord.ButtonStyle.success),
            _button("✖ 取消", cid(NO)),
        )
    if question.kind == "text":
        return ui.ActionRow(_button("✏️ 輸入回答", cid(TEXT), discord.ButtonStyle.primary))
    if len(question.options) + question.allow_other <= MAX_BUTTON_CHOICES:
        buttons = [
            _button(
                option_label(o.label, o.recommended),
                cid(str(i)),
                discord.ButtonStyle.primary if o.recommended else discord.ButtonStyle.secondary,
            )
            for i, o in enumerate(question.options)
        ]
        if question.allow_other:
            buttons.append(_button("其他…", cid(OTHER)))
        return ui.ActionRow(*buttons)
    select = ui.Select[ui.LayoutView](
        custom_id=cid(SELECT), placeholder="選擇一個", options=select_options(question)
    )
    return ui.ActionRow(select)


def render_questions(
    questions: tuple[Question, ...], reason: str | None, *, session_id: str, owner_id: int
) -> ui.Container[ui.LayoutView]:
    title = "❓ 需要你決定幾件事" if len(questions) > 1 else "❓ 需要你回答"
    header = f"### {title}" + (f"\n-# {_clip(reason, 200)}" if reason else "")
    items: list[ui.Item[ui.LayoutView]] = [ui.TextDisplay(header), ui.Separator()]
    controls: list[ui.Button[ui.LayoutView]] = []
    if len(questions) == 1:
        (question,) = questions
        items.append(ui.TextDisplay(f"**{_clip(question.prompt, 300)}**"))
        items.append(_single_controls(session_id, owner_id, question))
    else:
        body = "\n".join(
            f"**{i + 1}. {_clip(q.prompt, 300)}**\n{_choices_text(q)}"
            for i, q in enumerate(questions)
        )
        items.append(ui.TextDisplay(body))
        controls.append(
            _button(
                "📝 回答", choice_id(session_id, owner_id, -1, FORM), discord.ButtonStyle.primary
            )
        )
    # 只有一題的 confirm：「確定」就是推薦值，不用再放一顆
    single_confirm = len(questions) == 1 and questions[0].kind == "confirm"
    if recommended_answers(questions) and not single_confirm:
        controls.append(_button("⏭ 用推薦值", choice_id(session_id, owner_id, -1, RECOMMENDED)))
    if controls:
        items.append(ui.ActionRow(*controls))
    footer = "-# 只有提問的人可以回答"
    if any(q.kind == "single" and q.allow_other for q in questions):
        footer += " ・ 選「其他」可以自己輸入"
    items.append(ui.TextDisplay(footer))
    return ui.Container(*items, accent_color=theme.QUESTION_COLOR)
