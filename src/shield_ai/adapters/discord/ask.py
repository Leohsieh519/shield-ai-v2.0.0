"""提問區塊的按鈕、下拉選單與 Modal（docs/07-interaction-ui.md §6.2、§6.3、§8）。

用 `DynamicItem` 依 `custom_id` 樣式註冊，bot 重啟後舊卡片照樣能回答。題目本身不放在
`custom_id` 裡，按下時向 `AskHandler.waiting` 讀（app 層從 DB 的等待狀態讀回）。
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import discord
from discord import ui

from shield_ai.adapters.discord.interaction_sink import InteractionSink, can_post
from shield_ai.adapters.discord.renderer import MessageSink
from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.adapters.discord.ui.cards.question import (
    ASK,
    FORM,
    NO,
    OTHER,
    RECOMMENDED,
    SELECT,
    TEXT,
    YES,
    Answer,
    parse_choice,
    recommended_answers,
    select_options,
)
from shield_ai.agent.events import Question

ASK_FINISHED = "這個提問已經結束了。"
ASK_BUSY = "已經收到回答，正在處理。"
LABEL_CHARS = 45
"""Modal 裡 Label 標題的上限（Discord 規定）。"""
DESCRIPTION_CHARS = 100
TEXT_ANSWER_CHARS = 1000


@dataclass(frozen=True, slots=True)
class Waiting:
    owner_id: int
    """提問的人（以 DB 的等待紀錄為準，不只看 custom_id）。"""
    questions: tuple[Question, ...]


class AskHandler(Protocol):
    async def waiting(self, session_id: str) -> Waiting | None:
        """還在等待回答的提問；已經回答、取消或過期時回傳 None。"""
        ...

    async def answer(
        self,
        session_id: str,
        owner_id: int,
        questions: tuple[Question, ...],
        answers: dict[str, Answer],
        message: discord.Message | None,
        sink: MessageSink | None = None,
    ) -> bool:
        """交出答案並在同一張卡片（`message`）上繼續回答；已經有人交過答案時回傳 False。

        `sink` 有值時卡片經由它更新（bot 不能自己發訊息的地方，D6）。
        """
        ...


def ask_not_owner(owner_id: int) -> str:
    return f"這是 <@{owner_id}> 的提問，只有他可以回答。"


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _label(prompt: str, number: str = "") -> tuple[str, str | None]:
    """題目太長時，Label 放前段、description 放全文前 100 字。"""
    text = _clip(f"{number}{prompt}", LABEL_CHARS)
    description = _clip(prompt, DESCRIPTION_CHARS) if len(prompt) > LABEL_CHARS else None
    return text, description


async def _submit(
    handler: AskHandler,
    interaction: discord.Interaction,
    session_id: str,
    owner_id: int,
    questions: tuple[Question, ...],
    answers: dict[str, Answer],
) -> None:
    await interaction.response.defer()
    message = interaction.message
    # bot 不能自己發訊息的地方，卡片要經由這次 interaction 編輯（D6）
    sink = None if can_post(interaction) else InteractionSink(interaction, original=message)
    accepted = await handler.answer(session_id, owner_id, questions, answers, message, sink)
    if not accepted:
        await interaction.followup.send(ASK_BUSY, ephemeral=True)


class TextModal(ui.Modal):
    """一題的自由輸入：`text` 題型，或 `single` 選了「其他…」。"""

    def __init__(
        self,
        handler: AskHandler,
        session_id: str,
        owner_id: int,
        questions: tuple[Question, ...],
        question: Question,
    ) -> None:
        super().__init__(title="回答問題")
        self._args = (handler, session_id, owner_id, questions)
        self._question = question
        self.input = ui.TextInput[ui.Modal](
            style=discord.TextStyle.paragraph, max_length=TEXT_ANSWER_CHARS
        )
        text, description = _label(question.prompt)
        self.add_item(ui.Label(text=text, description=description, component=self.input))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        handler, session_id, owner_id, questions = self._args
        answers: dict[str, Answer] = {self._question.id: self.input.value}
        await _submit(handler, interaction, session_id, owner_id, questions, answers)


class FormModal(ui.Modal):
    """好幾題時一次填完（07 §6.2）。最多 4 題 + 1 個「其他」輸入框 = Modal 的 5 個元件。"""

    def __init__(
        self,
        handler: AskHandler,
        session_id: str,
        owner_id: int,
        questions: tuple[Question, ...],
    ) -> None:
        super().__init__(title="回答問題")
        self._args = (handler, session_id, owner_id, questions)
        self.fields: list[
            ui.Select[ui.Modal] | ui.RadioGroup[ui.Modal] | ui.TextInput[ui.Modal]
        ] = []
        for i, q in enumerate(questions):
            field: ui.Select[ui.Modal] | ui.RadioGroup[ui.Modal] | ui.TextInput[ui.Modal]
            if q.kind == "single":
                field = ui.Select(options=select_options(q))
            elif q.kind == "confirm":
                field = ui.RadioGroup(
                    options=[
                        discord.RadioGroupOption(label="是", value=YES),
                        discord.RadioGroupOption(label="否", value=NO),
                    ]
                )
            else:
                field = ui.TextInput(
                    style=discord.TextStyle.paragraph, max_length=TEXT_ANSWER_CHARS
                )
            self.fields.append(field)
            text, description = _label(q.prompt, f"{i + 1}. ")
            self.add_item(ui.Label(text=text, description=description, component=field))
        self.other: ui.TextInput[ui.Modal] | None = None
        if any(q.kind == "single" and q.allow_other for q in questions):
            self.other = ui.TextInput(required=False, max_length=TEXT_ANSWER_CHARS)
            self.add_item(
                ui.Label(
                    text="其他（選了「其他」才需要填）",
                    component=self.other,
                )
            )

    def answers(self) -> dict[str, Answer]:
        _, _, _, questions = self._args
        other = self.other.value.strip() if self.other is not None else ""
        answers: dict[str, Answer] = {}
        for q, field in zip(questions, self.fields, strict=True):
            if isinstance(field, ui.Select):
                value = field.values[0] if field.values else None
                if value == OTHER:
                    answers[q.id] = other
                elif value is not None:
                    answers[q.id] = q.options[int(value)].label
            elif isinstance(field, ui.RadioGroup):
                if field.value is not None:
                    answers[q.id] = field.value == YES
            else:
                answers[q.id] = field.value
        return answers

    async def on_submit(self, interaction: discord.Interaction) -> None:
        handler, session_id, owner_id, questions = self._args
        await _submit(handler, interaction, session_id, owner_id, questions, self.answers())


async def _on_choice(
    handler: AskHandler,
    interaction: discord.Interaction,
    custom_id: str,
    values: Sequence[str] = (),
) -> None:
    parsed = ids.decode(custom_id)
    choice = parse_choice(parsed.param) if parsed is not None else None
    if parsed is None or choice is None or parsed.expired:
        await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
        return
    session_id = parsed.session_id
    waiting = await handler.waiting(session_id)
    if waiting is None or not waiting.questions:
        await interaction.response.send_message(ASK_FINISHED, ephemeral=True)
        return
    owner_id, questions = waiting.owner_id, waiting.questions
    if interaction.user.id != owner_id:
        await interaction.response.send_message(ask_not_owner(owner_id), ephemeral=True)
        return

    picked = choice.choice
    if picked == RECOMMENDED:
        answers = recommended_answers(questions)
        await _submit(handler, interaction, session_id, owner_id, questions, answers)
        return
    if picked == FORM:
        await interaction.response.send_modal(FormModal(handler, session_id, owner_id, questions))
        return
    if not 0 <= choice.question < len(questions):
        await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
        return
    question = questions[choice.question]
    if picked == SELECT:
        picked = values[0]
    if picked in (OTHER, TEXT):
        modal = TextModal(handler, session_id, owner_id, questions, question)
        await interaction.response.send_modal(modal)
        return
    if picked in (YES, NO):
        answer: Answer = picked == YES
    else:
        answer = question.options[int(picked)].label
    await _submit(handler, interaction, session_id, owner_id, questions, {question.id: answer})


_PARAM = r"(?P<param>[0-9]+_-?[0-9]+_{choice})"
_BUTTON_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", ASK).replace(
    "(?P<param>[^:]*)",
    _PARAM.format(choice=rf"(?:[0-9]+|{OTHER}|{YES}|{NO}|{TEXT}|{FORM}|{RECOMMENDED})"),
)
_SELECT_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", ASK).replace(
    "(?P<param>[^:]*)", _PARAM.format(choice=SELECT)
)


def make_ask_items(handler: AskHandler) -> list[type[ui.DynamicItem[Any]]]:
    """提問區塊的按鈕與下拉選單 handler；由 bot 註冊成 dynamic items。"""

    class AskButton(ui.DynamicItem[ui.Button[Any]], template=_BUTTON_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Button(custom_id=custom_id))

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: ui.Item[Any], match: re.Match[str]
        ) -> "AskButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            await _on_choice(handler, interaction, self.custom_id)

    class AskSelect(ui.DynamicItem[ui.Select[Any]], template=_SELECT_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Select(custom_id=custom_id))

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: ui.Item[Any], match: re.Match[str]
        ) -> "AskSelect":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            data: Any = interaction.data or {}
            await _on_choice(handler, interaction, self.custom_id, data.get("values", []))

    return [AskButton, AskSelect]
