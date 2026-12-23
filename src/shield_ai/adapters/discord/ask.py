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
    ENTITY,
    ENTITY_KINDS,
    FORM,
    JOIN,
    NO,
    OTHER,
    RECOMMENDED,
    SELECT,
    TEXT,
    UPLOAD,
    YES,
    Answer,
    entity_answer,
    entity_select,
    parse_choice,
    recommended_answers,
    select_bounds,
    select_options,
)
from shield_ai.agent.events import FormField, Question
from shield_ai.agent.inbound import AttachmentRef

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

    async def refusal(self, interaction: discord.Interaction, owner_id: int) -> str | None:
        """現在不能回答的原因（緊急停止、被封鎖…）；可以時是 None。"""
        ...

    async def answer(
        self,
        session_id: str,
        owner_id: int,
        questions: tuple[Question, ...],
        answers: dict[str, Answer],
        message: discord.Message | None,
        sink: MessageSink | None = None,
        files: tuple[AttachmentRef, ...] = (),
    ) -> bool:
        """交出答案並在同一張卡片（`message`）上繼續回答；已經有人交過答案時回傳 False。

        `sink` 有值時卡片經由它更新（bot 不能自己發訊息的地方，D6）。
        `files` 是 `file` 題型上傳的檔案：app 層和一般附件一樣下載、審查，附件清單接在答案後面。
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
    files: tuple[AttachmentRef, ...] = (),
) -> None:
    if (refusal := await handler.refusal(interaction, owner_id)) is not None:
        await interaction.response.send_message(refusal, ephemeral=True)
        return
    await interaction.response.defer()
    message = interaction.message
    # bot 不能自己發訊息的地方，卡片要經由這次 interaction 編輯（D6）
    sink = None if can_post(interaction) else InteractionSink(interaction, original=message)
    accepted = await handler.answer(session_id, owner_id, questions, answers, message, sink, files)
    if not accepted:
        await interaction.followup.send(ASK_BUSY, ephemeral=True)


class TextModal(ui.Modal):
    """一題的自由輸入：`text` 題型，或 `single` / `multi` 選了「其他…」。"""

    def __init__(
        self,
        handler: AskHandler,
        session_id: str,
        owner_id: int,
        questions: tuple[Question, ...],
        question: Question,
        picked: Sequence[str] = (),
    ) -> None:
        super().__init__(title="回答問題")
        self._args = (handler, session_id, owner_id, questions)
        self._question = question
        self._picked = tuple(picked)
        """`multi` 除了「其他…」還選了哪些選項。"""
        self.input = ui.TextInput[ui.Modal](
            style=discord.TextStyle.paragraph, max_length=TEXT_ANSWER_CHARS
        )
        text, description = _label(question.prompt)
        self.add_item(ui.Label(text=text, description=description, component=self.input))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        handler, session_id, owner_id, questions = self._args
        answer = JOIN.join([*self._picked, self.input.value])
        answers: dict[str, Answer] = {self._question.id: answer}
        await _submit(handler, interaction, session_id, owner_id, questions, answers)


EMPTY_OTHER = "其他（沒有填內容）"
"""選了「其他」但沒填：Discord 不能讓輸入框只在選了「其他」時必填，照實告訴模型。"""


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
        self.fields: list[ModalField] = []
        for i, q in enumerate(questions):
            field: ModalField
            if q.kind in ("single", "multi"):
                options = select_options(q)
                low, high = select_bounds(q, len(options))
                field = ui.Select(options=options, min_values=low, max_values=high)
            elif q.kind in ENTITY_KINDS:
                field = entity_select(q)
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
        if any(q.kind in ("single", "multi") and q.allow_other for q in questions):
            self.other = ui.TextInput(required=False, max_length=TEXT_ANSWER_CHARS)
            self.add_item(
                ui.Label(
                    text="其他（選了「其他」才需要填）",
                    component=self.other,
                )
            )

    def answers(self) -> dict[str, Answer]:
        _, _, _, questions = self._args
        other = (self.other.value.strip() if self.other is not None else "") or EMPTY_OTHER
        answers: dict[str, Answer] = {}
        for q, field in zip(questions, self.fields, strict=True):
            if isinstance(field, ui.Select):
                labels = [other if v == OTHER else q.options[int(v)].label for v in field.values]
                if labels:
                    answers[q.id] = JOIN.join(labels)
            elif isinstance(field, ui.UserSelect | ui.ChannelSelect | ui.RoleSelect):
                if field.values:
                    answers[q.id] = entity_answer(q.kind, (v.id for v in field.values))
            elif isinstance(field, ui.RadioGroup):
                if field.value is not None:
                    answers[q.id] = field.value == YES
            else:
                answers[q.id] = field.value
        return answers

    async def on_submit(self, interaction: discord.Interaction) -> None:
        handler, session_id, owner_id, questions = self._args
        await _submit(handler, interaction, session_id, owner_id, questions, self.answers())


ModalField = (
    ui.Select[ui.Modal]
    | ui.UserSelect[ui.Modal]
    | ui.ChannelSelect[ui.Modal]
    | ui.RoleSelect[ui.Modal]
    | ui.RadioGroup[ui.Modal]
    | ui.TextInput[ui.Modal]
)


class UploadModal(ui.Modal):
    """`file` 題型：Modal 裡的 File Upload（07 §6.2）。檔案交給 app 層下載、審查。"""

    def __init__(
        self,
        handler: AskHandler,
        session_id: str,
        owner_id: int,
        questions: tuple[Question, ...],
    ) -> None:
        super().__init__(title="上傳檔案")
        self._args = (handler, session_id, owner_id, questions)
        question = questions[0]
        self.upload = ui.FileUpload[ui.Modal](
            min_values=question.min_values, max_values=question.max_values, required=True
        )
        text, description = _label(question.prompt)
        self.add_item(ui.Label(text=text, description=description, component=self.upload))

    def files(self) -> tuple[AttachmentRef, ...]:
        return tuple(
            AttachmentRef(a.id, a.filename, a.size, a.url, a.content_type)
            for a in self.upload.values
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        handler, session_id, owner_id, questions = self._args
        files = self.files()
        # 答案文字先寫幾個檔案；app 層下載後換成附件清單
        answers: dict[str, Answer] = {questions[0].id: f"上傳了 {len(files)} 個檔案"}
        await _submit(handler, interaction, session_id, owner_id, questions, answers, files)


EMPTY_FIELD = "（未填）"


class FieldsModal(ui.Modal):
    """`form` 題型：每個欄位一個元件（07 §6.2）。答案組成多行文字「欄位：值」。"""

    def __init__(
        self,
        handler: AskHandler,
        session_id: str,
        owner_id: int,
        questions: tuple[Question, ...],
    ) -> None:
        super().__init__(title=_clip(questions[0].prompt, 45))
        self._args = (handler, session_id, owner_id, questions)
        self.inputs: list[ui.TextInput[ui.Modal] | ui.Select[ui.Modal] | ui.Checkbox[ui.Modal]] = []
        for f in questions[0].fields:
            field: ui.TextInput[ui.Modal] | ui.Select[ui.Modal] | ui.Checkbox[ui.Modal]
            if f.kind == "select":
                field = ui.Select(
                    options=[
                        discord.SelectOption(label=o, value=str(i)) for i, o in enumerate(f.options)
                    ],
                    placeholder=f.placeholder,
                    min_values=1 if f.required else 0,
                    required=f.required,
                )
            elif f.kind == "checkbox":
                field = ui.Checkbox()
            else:
                field = ui.TextInput(
                    style=discord.TextStyle.paragraph,
                    max_length=TEXT_ANSWER_CHARS,
                    required=f.required,
                    placeholder=f.placeholder,
                )
            self.inputs.append(field)
            self.add_item(ui.Label(text=_clip(f.label, LABEL_CHARS), component=field))

    def answers(self) -> dict[str, Answer]:
        question = self._args[3][0]
        lines = [
            f"{f.label}：{_field_value(f, field)}"
            for f, field in zip(question.fields, self.inputs, strict=True)
        ]
        return {question.id: "\n".join(lines)}

    async def on_submit(self, interaction: discord.Interaction) -> None:
        handler, session_id, owner_id, questions = self._args
        await _submit(handler, interaction, session_id, owner_id, questions, self.answers())


def _field_value(
    f: FormField, field: ui.TextInput[ui.Modal] | ui.Select[ui.Modal] | ui.Checkbox[ui.Modal]
) -> str:
    if isinstance(field, ui.Checkbox):
        return "是" if field.value else "否"
    if isinstance(field, ui.Select):
        return f.options[int(field.values[0])] if field.values else EMPTY_FIELD
    return field.value.strip() or EMPTY_FIELD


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
    if picked == UPLOAD:
        # file 一定單獨問（ask_user 的參數檢查）
        await interaction.response.send_modal(UploadModal(handler, session_id, owner_id, questions))
        return
    if picked == FORM:
        # form 一定單獨問（ask_user 的參數檢查）
        modal_cls = FieldsModal if questions[0].kind == "form" else FormModal
        await interaction.response.send_modal(modal_cls(handler, session_id, owner_id, questions))
        return
    if not 0 <= choice.question < len(questions):
        await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
        return
    question = questions[choice.question]
    answer: Answer
    if picked == ENTITY:
        data: Any = interaction.data or {}
        answer = entity_answer(question.kind, data.get("values", []))
    elif picked == SELECT and question.kind == "multi":
        labels = [question.options[int(v)].label for v in values if v != OTHER]
        if OTHER in values:
            modal = TextModal(handler, session_id, owner_id, questions, question, labels)
            await interaction.response.send_modal(modal)
            return
        answer = JOIN.join(labels)
    else:
        if picked == SELECT:
            picked = values[0]
        if picked in (OTHER, TEXT):
            modal = TextModal(handler, session_id, owner_id, questions, question)
            await interaction.response.send_modal(modal)
            return
        answer = picked == YES if picked in (YES, NO) else question.options[int(picked)].label
    await _submit(handler, interaction, session_id, owner_id, questions, {question.id: answer})


_PARAM = r"(?P<param>[0-9]+_-?[0-9]+_{choice})"
_BUTTON_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", ASK).replace(
    "(?P<param>[^:]*)",
    _PARAM.format(choice=rf"(?:[0-9]+|{OTHER}|{YES}|{NO}|{TEXT}|{FORM}|{UPLOAD}|{RECOMMENDED})"),
)
_SELECT_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", ASK).replace(
    "(?P<param>[^:]*)", _PARAM.format(choice=f"(?:{SELECT}|{ENTITY})")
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
