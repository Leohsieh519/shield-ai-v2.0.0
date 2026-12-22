"""`ask_user` 的參數檢查與題目轉換（07 §6.1，#265）。"""

import pytest
from pydantic import ValidationError

from shield_ai.agent.ask_user import AskUserArgs, format_answers, to_event
from shield_ai.agent.events import Question

OPTIONS = [{"label": "A"}, {"label": "B", "recommended": True}, {"label": "C"}]


def _args(**question: object) -> AskUserArgs:
    return AskUserArgs.model_validate({"questions": [{"id": "q", "prompt": "選？", **question}]})


def test_multi_and_entity_kinds_keep_bounds() -> None:
    event = to_event(_args(kind="multi", options=OPTIONS, min_values=1, max_values=3))
    (question,) = event.questions
    assert (question.kind, question.min_values, question.max_values) == ("multi", 1, 3)
    assert [o.label for o in question.options] == ["A", "B", "C"]

    (who,) = to_event(_args(kind="user", max_values=2)).questions
    assert (who.kind, who.options, who.max_values) == ("user", (), 2)


@pytest.mark.parametrize(
    ("question", "error"),
    [
        ({"kind": "multi", "options": OPTIONS[:1]}, "multi 至少要有 2 個選項"),
        ({"kind": "role", "options": OPTIONS}, "只有 single、multi 可以有 options"),
        ({"kind": "user", "min_values": 3, "max_values": 2}, "min_values 不能大於 max_values"),
        ({"kind": "multi", "options": OPTIONS, "max_values": 4}, "max_values 不能超過選項數"),
        ({"kind": "channel", "max_values": 26}, "less than or equal to 25"),
        ({"kind": "form"}, "form 至少要有 1 個欄位"),
        ({"kind": "text", "fields": [{"id": "a", "label": "A"}]}, "只有 form 可以有 fields"),
        (
            {"kind": "form", "fields": [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}]},
            "欄位 id 不能重複",
        ),
        (
            {"kind": "form", "fields": [{"id": "a", "label": "A", "kind": "select"}]},
            "select 欄位至少要有 2 個選項",
        ),
        (
            {"kind": "form", "fields": [{"id": "a", "label": "A", "options": ["x"]}]},
            "只有 select 欄位可以有 options",
        ),
        ({"kind": "form", "fields": [{"id": str(i), "label": "A"} for i in range(6)]}, "at most 5"),
        ({"kind": "file", "max_values": 6}, "file 一次最多 5 個檔案"),
        ({"kind": "file", "options": OPTIONS}, "只有 single、multi 可以有 options"),
    ],
)
def test_invalid_questions_are_rejected(question: dict[str, object], error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        _args(**question)


def test_text_answers_for_new_kinds() -> None:
    questions = (Question("q", "選哪些？", "multi"), Question("who", "給誰？", "user"))
    text = format_answers(questions, {"q": "A、B", "who": "小明 <@1>"})
    assert text == "使用者的回答：\n- 選哪些？\n  回答：A、B\n- 給誰？\n  回答：小明 <@1>"


FIELDS = [
    {"id": "name", "label": "姓名", "placeholder": "王小明"},
    {"id": "size", "label": "尺寸", "kind": "select", "options": ["S", "M"], "required": False},
    {"id": "news", "label": "訂閱電子報", "kind": "checkbox"},
]


def test_form_fields_become_event() -> None:
    (question,) = to_event(_args(kind="form", fields=FIELDS)).questions
    assert question.kind == "form"
    name, size, news = question.fields
    assert (name.kind, name.required, name.placeholder) == ("text", True, "王小明")
    assert (size.kind, size.options, size.required) == ("select", ("S", "M"), False)
    assert news.kind == "checkbox"


def test_form_must_be_asked_alone() -> None:
    with pytest.raises(ValidationError, match="form、file 要單獨問"):
        AskUserArgs.model_validate(
            {
                "questions": [
                    {"id": "f", "prompt": "填寫", "kind": "form", "fields": FIELDS},
                    {"id": "t", "prompt": "補充？", "kind": "text"},
                ]
            }
        )


def test_file_must_be_asked_alone() -> None:
    (question,) = to_event(_args(kind="file", max_values=3)).questions
    assert (question.kind, question.max_values) == ("file", 3)
    with pytest.raises(ValidationError, match="form、file 要單獨問"):
        AskUserArgs.model_validate(
            {
                "questions": [
                    {"id": "f", "prompt": "上傳", "kind": "file"},
                    {"id": "t", "prompt": "補充？", "kind": "text"},
                ]
            }
        )


def test_full_option_list_drops_other_instead_of_the_last_option() -> None:
    """下拉選單最多 25 項：排滿時不放「其他…」，每個選項都選得到。"""
    options = [{"label": f"縣市 {i}"} for i in range(25)]
    (full,) = to_event(_args(kind="single", options=options)).questions
    assert len(full.options) == 25 and not full.allow_other
    (room,) = to_event(_args(kind="single", options=options[:24])).questions
    assert room.allow_other
