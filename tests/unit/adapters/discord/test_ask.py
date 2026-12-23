"""提問區塊的按鈕、下拉選單與 Modal（07 §6、§8：檢查版本、按的人、狀態）。"""

import re
from typing import Any

import pytest
from discord import app_commands, ui

from shield_ai.adapters.discord.ask import (
    ASK_BUSY,
    ASK_FINISHED,
    FieldsModal,
    FormModal,
    TextModal,
    UploadModal,
    Waiting,
    ask_not_owner,
    make_ask_items,
)
from shield_ai.adapters.discord.interaction_sink import InteractionSink
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.cards.question import Answer, choice_id
from shield_ai.agent.events import FormField, Option, Question
from shield_ai.agent.inbound import AttachmentRef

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
TOPICS = Question(
    "topics", "哪些主題？", "multi", (Option("營收"), Option("成本"), Option("人力")), max_values=3
)
WHO = Question("who", "要通知誰？", "user", max_values=2)
ROLE = Question("role", "哪個身分組？", "role")
SIGNUP = Question(
    "signup",
    "填寫報名資料",
    "form",
    fields=(
        FormField("name", "姓名", "text", placeholder="王小明"),
        FormField("size", "尺寸", "select", ("S", "M"), required=False),
        FormField("news", "訂閱電子報", "checkbox"),
    ),
)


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
        self,
        user_id: int,
        values: list[str] | None = None,
        *,
        bot_dm: bool = True,
        resolved: dict[str, Any] | None = None,
    ) -> None:
        self.user = type("U", (), {"id": user_id})()
        self.response = FakeResponse()
        self.followup = FakeFollowup()
        self.message = object()
        self.data: dict[str, Any] = {"values": values or []}
        if resolved is not None:
            self.data["resolved"] = resolved
        # 預設是和 bot 的私訊：bot 可以自己發訊息
        self.guild_id = None
        self.context = app_commands.AppCommandContext(dm_channel=bot_dm)


class FakeHandler:
    def __init__(self, questions: tuple[Question, ...] | None, *, accept: bool = True) -> None:
        self._questions = questions
        self._accept = accept
        self.answers: list[dict[str, Answer]] = []
        self.sinks: list[Any] = []
        self.files: list[tuple[Any, ...]] = []
        self.refused: str | None = None

    async def refusal(self, interaction: Any, owner_id: int) -> str | None:
        return self.refused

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
        files: tuple[Any, ...] = (),
    ) -> bool:
        assert (session_id, owner_id, questions) == (SESSION, OWNER, self._questions)
        assert message is not None
        self.answers.append(answers)
        self.sinks.append(sink)
        self.files.append(files)
        return self._accept


async def press(
    custom_id: str,
    handler: FakeHandler,
    *,
    user_id: int = OWNER,
    values: list[str] | None = None,
    resolved: dict[str, Any] | None = None,
) -> FakeInteraction:
    interaction = FakeInteraction(user_id, values, resolved=resolved)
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


async def test_form_other_without_text_is_not_reported_as_unanswered() -> None:
    modal = FormModal(FakeHandler((PERIOD, NOTE)), SESSION, OWNER, (PERIOD, NOTE))
    period = modal.fields[0]
    assert isinstance(period, ui.Select) and modal.other is not None
    period._values = ["other"]
    modal.other._value = "  "
    assert modal.answers()[PERIOD.id] == "其他（沒有填內容）"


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
    assert re.fullmatch(select, cid(0, "ent")) and not re.fullmatch(button, cid(0, "ent"))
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


async def test_multi_select_joins_labels() -> None:
    handler = FakeHandler((TOPICS,))
    await press(cid(0, "sel"), handler, values=["2", "0"])
    assert handler.answers == [{"topics": "人力、營收"}]


async def test_multi_other_opens_modal_and_keeps_picked() -> None:
    handler = FakeHandler((TOPICS,))
    interaction = await press(cid(0, "sel"), handler, values=["1", "other"])
    modal = interaction.response.modal
    assert isinstance(modal, TextModal) and handler.answers == []
    modal.input._value = "行銷"
    await modal.on_submit(FakeInteraction(OWNER))  # type: ignore[arg-type]
    assert handler.answers == [{"topics": "成本、行銷"}]


async def test_entity_select_answers_with_ids() -> None:
    handler = FakeHandler((WHO,))
    resolved = {"users": {"3": {"username": "ming"}}, "members": {"3": {"nick": "小明"}}}
    await press(cid(0, "ent"), handler, values=["3"], resolved=resolved)
    assert handler.answers == [{"who": "<@3>"}]  # 只放 mention，不放別人設的暱稱


async def test_entity_select_refuses_other_people() -> None:
    handler = FakeHandler((WHO,))
    interaction = await press(cid(0, "ent"), handler, user_id=8, values=["3"])
    assert handler.answers == [] and interaction.response.sent == [(ask_not_owner(OWNER), True)]


class FakeEntity:
    def __init__(self, id_: int, name: str) -> None:
        self.id, self.name, self.display_name = id_, name, f"{name}（暱稱）"


async def test_form_modal_supports_multi_and_entities() -> None:
    questions = (TOPICS, WHO, ROLE)
    modal = FormModal(FakeHandler(questions), SESSION, OWNER, questions)
    topics, who, role = modal.fields
    assert isinstance(topics, ui.Select) and (topics.min_values, topics.max_values) == (1, 3)
    assert isinstance(who, ui.UserSelect) and who.max_values == 2 and who.required
    assert isinstance(role, ui.RoleSelect) and modal.other is not None

    topics._values = ["0", "other"]
    modal.other._value = "行銷"
    who._values = [FakeEntity(3, "ming"), FakeEntity(4, "hua")]  # type: ignore[list-item]
    role._values = [FakeEntity(5, "管理員")]  # type: ignore[list-item]
    assert modal.answers() == {
        "topics": "營收、行銷",
        "who": "<@3>、<@4>",
        "role": "<@&5>",
    }


async def test_form_question_opens_fields_modal() -> None:
    handler = FakeHandler((SIGNUP,))
    interaction = await press(cid(0, "form"), handler)
    modal = interaction.response.modal
    assert isinstance(modal, FieldsModal) and handler.answers == []
    name, size, news = modal.inputs
    assert isinstance(name, ui.TextInput) and name.required and name.placeholder == "王小明"
    assert isinstance(size, ui.Select) and not size.required and size.min_values == 0
    assert isinstance(news, ui.Checkbox)

    name._value = " 小明 "
    news._value = True
    await modal.on_submit(FakeInteraction(OWNER))  # type: ignore[arg-type]
    assert handler.answers == [{"signup": "姓名：小明\n尺寸：（未填）\n訂閱電子報：是"}]

    size._values = ["1"]
    news._value = False
    assert modal.answers() == {"signup": "姓名：小明\n尺寸：M\n訂閱電子報：否"}


class FakeAttachment:
    def __init__(self, id_: int, filename: str) -> None:
        self.id, self.filename, self.size = id_, filename, 10
        self.url, self.content_type = f"https://cdn/{filename}", "application/pdf"


async def test_file_question_uploads_through_modal() -> None:
    upload = Question("doc", "請上傳報告", "file", min_values=1, max_values=2)
    handler = FakeHandler((upload,))
    interaction = await press(cid(0, "file"), handler)
    modal = interaction.response.modal
    assert isinstance(modal, UploadModal) and handler.answers == []
    assert (modal.upload.min_values, modal.upload.max_values) == (1, 2)
    modal.upload._values = [FakeAttachment(5, "a.pdf"), FakeAttachment(6, "b.pdf")]  # type: ignore[list-item]
    await modal.on_submit(FakeInteraction(OWNER))  # type: ignore[arg-type]
    assert handler.answers == [{"doc": "上傳了 2 個檔案"}]
    assert handler.files == [
        (
            AttachmentRef(5, "a.pdf", 10, "https://cdn/a.pdf", "application/pdf"),
            AttachmentRef(6, "b.pdf", 10, "https://cdn/b.pdf", "application/pdf"),
        )
    ]


async def test_upload_button_refuses_other_people() -> None:
    upload = Question("doc", "請上傳報告", "file")
    handler = FakeHandler((upload,))
    interaction = await press(cid(0, "file"), handler, user_id=8)
    assert interaction.response.modal is None
    assert interaction.response.sent == [(ask_not_owner(OWNER), True)]


async def test_blocked_user_cannot_answer() -> None:
    # 緊急停止、被封鎖時不交出答案；等待中的提問保留（#360）
    handler = FakeHandler((PERIOD,))
    handler.refused = "維護中"
    interaction = await press(cid(0, "1"), handler)
    assert handler.answers == [] and not interaction.response.deferred
    assert interaction.response.sent == [("維護中", True)]
