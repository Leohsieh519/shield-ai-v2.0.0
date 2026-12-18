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
        ({"kind": "form"}, "Input should be"),  # 還沒做的題型
    ],
)
def test_invalid_questions_are_rejected(question: dict[str, object], error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        _args(**question)


def test_text_answers_for_new_kinds() -> None:
    questions = (Question("q", "選哪些？", "multi"), Question("who", "給誰？", "user"))
    text = format_answers(questions, {"q": "A、B", "who": "小明 <@1>"})
    assert text == "使用者的回答：\n- 選哪些？\n  回答：A、B\n- 給誰？\n  回答：小明 <@1>"
