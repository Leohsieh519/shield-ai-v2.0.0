"""提問區塊（07 §6.2、§6.3）：快照、元件預算、custom_id。"""

import dataclasses
import json
import os
from pathlib import Path
from typing import Any

import pytest
from discord import ui

from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.budget import MAX_COMPONENTS
from shield_ai.adapters.discord.ui.cards.question import (
    Choice,
    choice_id,
    entity_answer,
    parse_choice,
    recommended,
    recommended_answers,
    render_questions,
    select_bounds,
    select_options,
    summarize,
)
from shield_ai.adapters.discord.ui.ids import MAX_LENGTH, decode
from shield_ai.agent.ask_user import AskUserArgs, to_event
from shield_ai.agent.events import FormField, Option, Question

SNAPSHOTS = Path(__file__).parent / "snapshots"
SESSION = "f" * 32

PERIOD = Question(
    "period",
    "報告要涵蓋哪段期間？",
    "single",
    (Option("2026 全年", recommended=True), Option("只看下半年"), Option("2024–2026")),
)
FORMAT = Question(
    "format",
    "輸出格式？",
    "single",
    tuple(Option(f"格式 {i}", description="說明", recommended=i == 0) for i in range(8)),
)
OK = Question("ok", "要寄出嗎？", "confirm")
NOTE = Question("note", "還有什麼要補充？", "text")
TOPICS = Question(
    "topics",
    "要涵蓋哪些主題？",
    "multi",
    (Option("營收", recommended=True), Option("成本", recommended=True), Option("人力")),
    max_values=3,
)
WHO = Question("who", "要通知誰？", "user", min_values=1, max_values=3)
WHERE = Question("where", "貼到哪個頻道？", "channel", allow_other=False)
SIGNUP = Question(
    "signup",
    "填寫報名資料",
    "form",
    fields=(FormField("name", "姓名", "text"), FormField("news", "訂閱電子報", "checkbox")),
)

CASES: dict[str, tuple[tuple[Question, ...], str | None]] = {
    "single_buttons": ((PERIOD,), None),
    "single_select": ((FORMAT,), None),
    "single_confirm": ((OK,), None),
    "single_text": ((NOTE,), None),
    "single_multi": ((TOPICS,), None),
    "single_user": ((WHO,), None),
    "single_channel": ((WHERE,), None),
    "single_form": ((SIGNUP,), None),
    "multi_new_kinds": ((TOPICS, WHO, WHERE), None),
    "multi": ((PERIOD, FORMAT, OK, NOTE), "為了讓報告符合你的需求"),
}


def _components(questions: tuple[Question, ...], reason: str | None = None) -> Any:
    view = ui.LayoutView()
    view.add_item(render_questions(questions, reason, session_id=SESSION, owner_id=7))
    return view.to_components()  # type: ignore[no-untyped-call]


def _text(questions: tuple[Question, ...]) -> str:
    return json.dumps(_components(questions), ensure_ascii=False)


@pytest.mark.parametrize("name", CASES)
def test_snapshot(name: str) -> None:
    actual = json.dumps(_components(*CASES[name]), ensure_ascii=False, indent=2) + "\n"
    path = SNAPSHOTS / f"question_{name}.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8")


def test_purple_and_leaves_room_for_answer_card() -> None:
    worst = tuple(
        Question(
            f"q{i}", "很長的題目" * 100, "single", tuple(Option("選項" * 50) for _ in range(4))
        )
        for i in range(4)
    )
    view = ui.LayoutView()
    container = render_questions(worst, "原因" * 200, session_id=SESSION, owner_id=7)
    view.add_item(container)
    assert container.accent_color == theme.QUESTION_COLOR
    # 回答卡本身最多約 4 個元件（Container、答案、狀態行、停止鈕）
    assert view.total_children_count <= MAX_COMPONENTS - 4


def test_custom_id_round_trip_and_length() -> None:
    custom_id = choice_id(SESSION, 12345678901234567890, 3, "other")
    assert len(custom_id) <= MAX_LENGTH
    parsed = decode(custom_id)
    assert parsed is not None and parsed.action == "ask" and parsed.session_id == SESSION
    assert parse_choice(parsed.param) == Choice(12345678901234567890, 3, "other")
    assert parse_choice(choice_id(SESSION, 1, -1, "form").rsplit(":", 1)[1]) == Choice(
        1, -1, "form"
    )
    assert parse_choice("bad") is None
    assert parse_choice("x_1_2") is None


def test_buttons_until_five_choices_then_select() -> None:
    assert "2026 全年（推薦）" in _text((PERIOD,))
    assert '"type": 3' not in _text((PERIOD,))
    assert '"type": 3' in _text((FORMAT,))  # 8 個選項用下拉選單


def test_select_options_values_and_other() -> None:
    options = select_options(FORMAT)
    assert [o.value for o in options] == [*map(str, range(8)), "other"]
    assert options[0].label == "格式 0（推薦）"


def test_multiple_questions_open_form() -> None:
    text = _text((PERIOD, OK))
    assert "📝 回答" in text and "⏭ 用推薦值" in text
    assert "1. 報告要涵蓋哪段期間？" in text and "2. 要寄出嗎？" in text


def test_recommended_button_only_when_useful() -> None:
    assert "⏭ 用推薦值" not in _text((OK,))  # 「確定」就是推薦值
    assert "⏭ 用推薦值" not in _text((NOTE,))  # 沒有推薦值
    assert "⏭ 用推薦值" in _text((PERIOD,))


def test_recommended_values() -> None:
    assert recommended(PERIOD) == "2026 全年"
    assert recommended(OK) is True
    assert recommended(NOTE) is None
    assert recommended_answers((PERIOD, OK, NOTE)) == {"period": "2026 全年", "ok": True}


def test_summarize() -> None:
    line = summarize((PERIOD, OK, NOTE), {"period": "只看下半年", "ok": False})
    assert line == "✔ 報告要涵蓋哪段期間？：只看下半年 ・ 要寄出嗎？：否 ・ 還有什麼要補充？：—"


def test_multi_without_max_values_can_pick_everything() -> None:
    options = [
        {"label": "營收", "recommended": True},
        {"label": "成本", "recommended": True},
        {"label": "人力"},
    ]
    asked = AskUserArgs.model_validate(
        {"questions": [{"id": "q", "prompt": "要放哪些？", "kind": "multi", "options": options}]}
    )
    [question] = to_event(asked).questions
    assert select_bounds(question, len(select_options(question))) == (1, 4)  # 含「其他…」
    assert recommended(question) == "營收、成本" and "（可選 1–4 個）" in _text((question,))
    limited = dataclasses.replace(question, max_values=2)
    assert select_bounds(limited, 4) == (1, 2)
    single = dataclasses.replace(question, kind="single")
    assert select_bounds(single, 4) == (1, 1)


def test_multi_select_bounds_include_other() -> None:
    row, _ = [c for c in _components((TOPICS,))[0]["components"] if c["type"] == 1]  # 推薦值鈕
    (select,) = row["components"]
    assert (select["min_values"], select["max_values"]) == (1, 3)
    assert [o["value"] for o in select["options"]] == ["0", "1", "2", "other"]


@pytest.mark.parametrize(("question", "kind"), [(WHO, 5), (WHERE, 8)])
def test_entity_select_type(question: Question, kind: int) -> None:
    (row,) = [c for c in _components((question,))[0]["components"] if c["type"] == 1]
    (select,) = row["components"]
    assert select["type"] == kind
    assert decode(select["custom_id"]) is not None and select["custom_id"].endswith("_0_ent")


def test_new_kinds_recommended_and_choices() -> None:
    assert recommended(TOPICS) == "營收、成本"
    assert recommended(WHO) is None
    assert recommended(dataclasses.replace(TOPICS, min_values=3)) is None  # 推薦的只有 2 個
    text = _text((TOPICS, WHO, WHERE))
    assert "（可選 1–3 個）" in text and "選擇成員（可選 1–3 個）" in text and "選擇頻道" in text


def test_entity_answers_only_mentions() -> None:
    # 名稱是別人自己設的，不交給模型（#266 審查）
    assert entity_answer("user", ["1", 2]) == "<@1>、<@2>"
    assert entity_answer("channel", [9]) == "<#9>"
    assert entity_answer("role", [5]) == "<@&5>"


def test_file_has_upload_button() -> None:
    upload = Question("doc", "請上傳報告", "file", max_values=2)
    text = _text((upload,))
    assert "📎 上傳檔案" in text and "_0_file" in text and "⏭ 用推薦值" not in text


def test_form_has_fill_button_and_no_recommended() -> None:
    text = _text((SIGNUP,))
    assert "📝 填寫" in text and "⏭ 用推薦值" not in text
    assert recommended(SIGNUP) is None
