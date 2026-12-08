"""提問區塊的按鈕、下拉選單與 Modal（07 §6、§8：檢查版本、按的人、狀態）。"""

import re
from typing import Any

import pytest
from discord import app_commands, ui

from shield_ai.adapters.discord.ask import (
    ASK_BUSY,
    ASK_FINISHED,
    FormModal,
    TextModal,
    Waiting,
    ask_not_owner,
    make_ask_items,
)
from shield_ai.adapters.discord.interaction_sink import InteractionSink
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.cards.question import Answer, choice_id
from shield_ai.agent.events import Option, Question

SESSION = "a" * 32
OWNER = 7
PERIOD = Question(
    "period",
    "報告要涵蓋哪段期間？",
    "single",
    (Option("2026 全年", recommended=True), Option("只看下半年")),
)
OK = Question("ok", "要寄出嗎？", "confirm")
NOTE = Question("note", "還有什麼要補充？", "text")


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.modal: Any = None
        self.deferred = False

    async def send_message(self, content: str, *, ephemeral: bool = False) -> None:
        self.sent.append((content, ephemeral))

    async def send_modal(self, modal: Any) -> None:
        self.modal = modal

    async def defer(self) -> None:
        self.deferred = True


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []

    async def send(self, content: str, *, ephemeral: bool = False) -> None:
        self.sent.append((content, ephemeral))


class FakeInteraction:
    def __init__(
        self, user_id: int, values: list[str] | None = None, *, bot_dm: bool = True
    ) -> None:
        self.user = type("U", (), {"id": user_id})()
        self.response = FakeResponse()
        self.followup = FakeFollowup()
        self.message = object()
        self.data = {"values": values or []}
        # 預設是和 bot 的私訊：bot 可以自己發訊息
        self.guild_id = None
        self.context = app_commands.AppCommandContext(dm_channel=bot_dm)


class FakeHandler:
    def __init__(self, questions: tuple[Question, ...] | None, *, accept: bool = True) -> None:
        self._questions = questions
        self._accept = accept
        self.answers: list[dict[str, Answer]] = []
        self.sinks: list[Any] = []

    async def waiting(self, session_id: str) -> Waiting | None:
        if session_id != SESSION or self._questions is None:
            return None
        return Waiting(OWNER, self._questions)

    async def answer(
        self,
        session_id: str,
        owner_id: int,
        questions: tuple[Question, ...],
        answers: dict[str, Answer],
        message: Any,
        sink: Any = None,
    ) -> bool:
        assert (session_id, owner_id, questions) == (SESSION, OWNER, self._questions)
        assert message is not None
        self.answers.append(answers)
        self.sinks.append(sink)
        return self._accept


async def press(
    custom_id: str,
    handler: FakeHandler,
    *,
    user_id: int = OWNER,
    values: list[str] | None = None,
) -> FakeInteraction:
    interaction = FakeInteraction(user_id, values)
    for cls in make_ask_items(handler):
        template = cls.__discord_ui_compiled_template__  # type: ignore[attr-defined]
        if match := re.fullmatch(template, custom_id):
            item = await cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
            await item.callback(interaction)  # type: ignore[arg-type]
            return interaction
    raise AssertionError(f"沒有 handler 認得 {custom_id}")


def cid(question: int, choice: str, session_id: str = SESSION) -> str:
    return choice_id(session_id, OWNER, question, choice)


@pytest.mark.parametrize(
    ("questions", "custom_id", "values", "expected"),
    [
        ((PERIOD,), cid(0, "1"), None, {"period": "只看下半年"}),
        ((PERIOD,), cid(0, "sel"), ["0"], {"period": "2026 全年"}),
        ((OK,), cid(0, "yes"), None, {"ok": True}),
        ((OK,), cid(0, "no"), None, {"ok": False}),
        ((PERIOD, OK, NOTE), cid(-1, "rec"), None, {"period": "2026 全年", "ok": True}),
    ],
)
async def test_choice_submits_answer(
    questions: tuple[Question, ...],
    custom_id: str,
    values: list[str] | None,
    expected: dict[str, Answer],
) -> None:
    handler = FakeHandler(questions)
    interaction = await press(custom_id, handler, values=values)
    assert handler.answers == [expected]
    assert interaction.response.deferred and interaction.followup.sent == []


@pytest.mark.parametrize(
    ("custom_id", "user_id", "reply"),
    [
        (cid(0, "1"), 8, ask_not_owner(OWNER)),
        # custom_id 被改成自己的 id 也沒用：以 DB 的提問者為準
        (choice_id(SESSION, 8, 0, "1"), 8, ask_not_owner(OWNER)),
        (cid(0, "1", session_id="b" * 32), OWNER, ASK_FINISHED),
        (f"sa:0:ask:{SESSION}:{OWNER}_0_1", OWNER, theme.EXPIRED_BUTTON),
        (cid(5, "1"), OWNER, theme.EXPIRED_BUTTON),
    ],
)
async def test_refusals_are_ephemeral_and_do_not_answer(
    custom_id: str, user_id: int, reply: str
) -> None:
    handler = FakeHandler((PERIOD,))
    interaction = await press(custom_id, handler, user_id=user_id)
    assert handler.answers == []
    assert interaction.response.sent == [(reply, True)]


async def test_already_answered_says_busy() -> None:
    handler = FakeHandler((PERIOD,), accept=False)
    interaction = await press(cid(0, "0"), handler)
    assert interaction.followup.sent == [(ASK_BUSY, True)]


@pytest.mark.parametrize(
    ("questions", "custom_id", "values"),
    [
        ((PERIOD,), cid(0, "other"), None),
        ((PERIOD,), cid(0, "sel"), ["other"]),
        ((NOTE,), cid(0, "text"), None),
    ],
)
async def test_free_text_opens_modal(
    questions: tuple[Question, ...], custom_id: str, values: list[str] | None
) -> None:
    handler = FakeHandler(questions)
    interaction = await press(custom_id, handler, values=values)
    modal = interaction.response.modal
    assert isinstance(modal, TextModal) and handler.answers == []
    modal.input._value = "自己打的"
    await modal.on_submit(FakeInteraction(OWNER))  # type: ignore[arg-type]
    assert handler.answers == [{questions[0].id: "自己打的"}]


async def test_form_modal_collects_every_answer() -> None:
    questions = (PERIOD, OK, NOTE)
    handler = FakeHandler(questions)
    interaction = await press(cid(-1, "form"), handler)
    modal = interaction.response.modal
    assert isinstance(modal, FormModal)
    assert len(modal.children) == 4  # 3 題 + 「其他」
    period, ok, note = modal.fields
    assert isinstance(period, ui.Select) and isinstance(ok, ui.RadioGroup)
    assert isinstance(note, ui.TextInput) and modal.other is not None

    period._values = ["other"]
    ok._value = "no"
    note._value = "請用表格"
    modal.other._value = " 2025 全年 "
    assert modal.answers() == {"period": "2025 全年", "ok": False, "note": "請用表格"}

    period._values = ["1"]
    ok._value = None
    assert modal.answers() == {"period": "只看下半年", "note": "請用表格"}

    await modal.on_submit(FakeInteraction(OWNER))  # type: ignore[arg-type]
    assert handler.answers == [{"period": "只看下半年", "note": "請用表格"}]


async def test_form_without_other_option_has_no_other_input() -> None:
    modal = FormModal(FakeHandler((OK, NOTE)), SESSION, OWNER, (OK, NOTE))
    assert modal.other is None and len(modal.children) == 2


def test_templates_only_match_ask_action() -> None:
    button, select = (
        cls.__discord_ui_compiled_template__  # type: ignore[attr-defined]
        for cls in make_ask_items(FakeHandler(None))
    )
    assert re.fullmatch(button, cid(0, "3")) and not re.fullmatch(button, cid(0, "sel"))
    assert re.fullmatch(select, cid(0, "sel")) and not re.fullmatch(select, cid(0, "3"))
    assert not re.fullmatch(button, f"sa:1:stop:{SESSION}:{OWNER}")


async def test_answer_where_bot_cannot_post_edits_through_interaction() -> None:
    handler = FakeHandler((PERIOD,))
    interaction = FakeInteraction(OWNER, bot_dm=False)  # 使用者之間的私訊（使用者安裝的 App）
    for cls in make_ask_items(handler):
        template = cls.__discord_ui_compiled_template__  # type: ignore[attr-defined]
        if match := re.fullmatch(template, cid(0, "1")):
            item = await cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
            await item.callback(interaction)  # type: ignore[arg-type]
    (sink,) = handler.sinks
    assert isinstance(sink, InteractionSink)
    assert sink._original is interaction.message  # 編輯按鈕所在的那張卡片


async def test_answer_where_bot_can_post_uses_channel() -> None:
    handler = FakeHandler((PERIOD,))
    await press(cid(0, "1"), handler)
    assert handler.sinks == [None]
