"""回答卡快照測試（07 §9）。

改版時用 `UPDATE_SNAPSHOTS=1 uv run pytest` 更新快照，PR 可以看到 JSON 差異。
"""

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.budget import CHUNK_LIMIT, within_limits
from shield_ai.adapters.discord.ui.cards.answer import (
    MAX_PLAN_ITEMS,
    MAX_SOURCE_URL,
    MAX_SOURCES,
    AnswerState,
    _footer,
    render_answer,
    render_sources,
    tool_status,
)
from shield_ai.adapters.discord.ui.cards.queue import Queueing
from shield_ai.agent.events import ModelOption, PlanItem, Queued

SNAPSHOTS = Path(__file__).parent / "snapshots"
PLAN = (
    PlanItem("確認研究範圍", "done"),
    PlanItem("搜尋官方政策文件", "in_progress"),
    PlanItem("整理成報告", "pending"),
)

CASES: dict[str, tuple[AnswerState, str]] = {
    "thinking": (AnswerState(), ""),
    "tool_running": (AnswerState(status=tool_status("web_search")), ""),
    "streaming": (AnswerState(text="台中明天", status=None), "台中明天"),
    "streaming_with_tool": (
        AnswerState(text="先查一下", status=tool_status("fetch_url")),
        "先查一下",
    ),
    "done": (
        AnswerState(text="明天晴。", status=None, done=True, model="deepseek-chat", elapsed_s=3.21),
        "明天晴。",
    ),
    "done_fallback": (
        AnswerState(
            text="明天晴。",
            status=None,
            done=True,
            model="qwen-plus",
            fallback_from="deepseek-chat",
            elapsed_s=8.0,
        ),
        "明天晴。",
    ),
    "done_new_conversation": (
        AnswerState(
            text="明天晴。",
            status=None,
            done=True,
            model="deepseek-chat",
            elapsed_s=3.21,
            new_conversation=True,
        ),
        "明天晴。",
    ),
    "done_incognito": (
        AnswerState(
            text="明天晴。",
            status=None,
            done=True,
            model="deepseek-chat",
            elapsed_s=3.21,
            incognito=True,
        ),
        "明天晴。",
    ),
    "failed": (
        AnswerState(text="查到一半", status=None, error="模型暫時無法使用", elapsed_s=2.0),
        "查到一半",
    ),
    "streaming_with_stop": (
        AnswerState(text="台中明天", status=None, stop_id="sa:1:stop:abc123:7"),
        "台中明天",
    ),
    "with_plan": (AnswerState(text="進行中", status=None, plan=PLAN), "進行中"),
    "task_running": (
        AnswerState(
            status="🔎 使用 web_search…",
            plan=PLAN,
            task_id="abc123",
            stop_id="sa:1:stop:abc123:7",
            activity=("🔎 使用 web_search…", "🔎 使用 fetch_url…"),
            tool_calls=2,
            elapsed_s=12.4,
        ),
        "",
    ),
    "task_paused": (
        AnswerState(
            status="⏸ 已暫停。按「繼續」接著做。", plan=PLAN, task_id="abc123", paused=True
        ),
        "",
    ),
    "task_done_limit": (
        AnswerState(
            text="目前的結果",
            status=None,
            plan=PLAN,
            done=True,
            limit=True,
            model="deepseek-chat",
            elapsed_s=42.0,
            task_id="abc123",
        ),
        "目前的結果",
    ),
    "done_remembered": (
        AnswerState(
            text="好，記住了。",
            status=None,
            done=True,
            model="deepseek-chat",
            elapsed_s=1.0,
            remembered=1,
            undo_id="sa:1:undo:7:12",
            follow_id="sa:1:follow:abc123:7",
        ),
        "好，記住了。",
    ),
    "done_with_follow": (
        AnswerState(
            text="明天晴。",
            status=None,
            done=True,
            model="deepseek-chat",
            elapsed_s=3.21,
            stop_id="sa:1:stop:abc123:7",
            follow_id="sa:1:follow:abc123:7",
        ),
        "明天晴。",
    ),
}


def _components(state: AnswerState, part: str, **kwargs: Any) -> Any:
    return render_answer(state, part, **kwargs).to_components()  # type: ignore[no-untyped-call]


@pytest.mark.parametrize("name", CASES)
def test_snapshot(name: str) -> None:
    state, part = CASES[name]
    actual = json.dumps(_components(state, part), ensure_ascii=False, indent=2) + "\n"
    path = SNAPSHOTS / f"answer_{name}.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        path.write_text(actual, encoding="utf-8", newline="\n")
    assert actual == path.read_text(encoding="utf-8")


def test_status_line_never_contains_tool_arguments() -> None:
    assert tool_status("web_search") == "🔎 使用 web_search…"


def test_failed_card_is_red_without_cursor() -> None:
    state, part = CASES["failed"]
    (container,) = _components(state, part)
    assert container["accent_color"] == theme.RED
    assert theme.CURSOR not in json.dumps(container, ensure_ascii=False)


def test_only_last_part_has_cursor_and_footer() -> None:
    state = AnswerState(text="x", status=None)
    first = json.dumps(_components(state, "第一段", first=True, last=False), ensure_ascii=False)
    last = json.dumps(_components(state, "第二段", first=False, last=True), ensure_ascii=False)
    assert theme.CURSOR not in first and theme.CURSOR in last


def test_worst_case_fits_budget() -> None:
    plan = tuple(PlanItem("很長的步驟說明" * 20, "pending") for _ in range(MAX_PLAN_ITEMS + 5))
    state = AnswerState(
        text="字",
        status=tool_status("web_search"),
        plan=plan,
        error="模型暫時無法使用",
        model="m" * 200,
        fallback_from="f" * 200,
        elapsed_s=999.9,
        new_conversation=True,
        stop_id="sa:1:stop:" + "f" * 32 + ":" + "9" * 20,
    )
    view = render_answer(state, "字" * CHUNK_LIMIT)
    assert within_limits(view)


def _has_button(state: AnswerState, **kwargs: Any) -> bool:
    return '"custom_id": "sa:1:stop:' in json.dumps(_components(state, "x", **kwargs))


@pytest.mark.parametrize(
    ("state", "shown"),
    [
        (AnswerState(stop_id="sa:1:stop:s:7"), True),  # 思考中
        (AnswerState(text="x", status=None, stop_id="sa:1:stop:s:7"), True),
        (AnswerState(text="x", done=True, stop_id="sa:1:stop:s:7"), False),
        (AnswerState(text="x", error="已停止", stop_id="sa:1:stop:s:7"), False),
        (AnswerState(text="x", status=None), False),  # 沒有 stop_id
    ],
)
def test_stop_button_only_while_running(state: AnswerState, shown: bool) -> None:
    assert _has_button(state) is shown


def _pressable(state: AnswerState, part: str = "") -> dict[str, int | None]:
    """卡片上可以按的元件：名稱 → 元件 id。"""
    view = render_answer(state, part)
    ids = [item.id for item in view.walk_children() if item.id is not None]
    assert len(ids) == len(set(ids))  # 同一則訊息重複的話 Discord 會拒絕
    return {
        str(getattr(item, "label", None) or getattr(item, "placeholder", None)): item.id
        for item in view.walk_children()
        if item.is_dispatchable()
    }


def test_pressable_ids_stay_the_same_while_the_card_changes() -> None:
    """執行中的卡片會自己更新：元件數量變了，按下的那顆不能換編號（#689）。"""
    running = AnswerState(stop_id="sa:1:stop:s:7", task_id="s")
    options = (ModelOption("3", "deepseek/DeepSeek Flash", "這次扣 2 點"),)
    task = replace(running, plan=PLAN)
    cards = [
        _pressable(running),
        _pressable(replace(running, queue=Queueing(Queued(2, "x", options), "s", 7))),
        _pressable(replace(task, queue=Queueing(Queued(2, "x", options), "s", 7))),
        _pressable(replace(task, status="💭 整理結果中…")),
        _pressable(replace(task, status=None, tool_calls=1, activity=("🔎",)), "先查一下"),
        _pressable(replace(task, paused=True)),
    ]
    seen: dict[str, set[int | None]] = {}
    for card in cards:
        for name, number in card.items():
            seen.setdefault(name, set()).add(number)
    assert len(seen) == 5  # 停止、暫停、補充指示、繼續、換模型
    assert all(len(numbers) == 1 and None not in numbers for numbers in seen.values())
    assert len(set.union(*seen.values())) == len(seen)


def test_stop_button_only_on_last_part() -> None:
    state = AnswerState(text="x", status=None, stop_id="sa:1:stop:s:7")
    assert not _has_button(state, first=True, last=False)


FOLLOW_ID = "sa:1:follow:" + "f" * 32 + ":" + "9" * 20


@pytest.mark.parametrize(
    ("state", "kwargs", "shown"),
    [
        (AnswerState(text="x", done=True, follow_id=FOLLOW_ID), {}, True),
        (AnswerState(text="x", status=None, follow_id=FOLLOW_ID), {}, False),  # 還在串流
        (AnswerState(text="x", error="已停止", follow_id=FOLLOW_ID), {}, False),
        (AnswerState(text="x", done=True, follow_id=FOLLOW_ID), {"last": False}, False),
        (AnswerState(text="x", done=True), {}, False),  # 沒有 follow_id
    ],
)
def test_follow_button_only_on_finished_last_part(
    state: AnswerState, kwargs: dict[str, Any], shown: bool
) -> None:
    # 11 §2.2：完成的回答卡才有「💬 接著問」，而且不會和停止鈕同時出現
    dumped = json.dumps(_components(state, "x", **kwargs))
    assert (FOLLOW_ID in dumped) is shown
    assert '"custom_id": "sa:1:stop:' not in dumped or not shown


def test_finished_card_with_follow_fits_budget() -> None:
    state = AnswerState(
        text="字",
        done=True,
        model="m" * 200,
        fallback_from="f" * 200,
        elapsed_s=999.9,
        new_conversation=True,
        plan=tuple(PlanItem("步驟" * 20, "done") for _ in range(MAX_PLAN_ITEMS + 5)),
        follow_id=FOLLOW_ID,
    )
    assert within_limits(render_answer(state, "字" * CHUNK_LIMIT))


UNDO_ID = "sa:1:undo:" + "9" * 20 + ":12-13"


@pytest.mark.parametrize(
    ("state", "kwargs", "shown"),
    [
        (AnswerState(text="x", done=True, remembered=2, undo_id=UNDO_ID), {}, True),
        (AnswerState(text="x", error="已停止", remembered=1, undo_id=UNDO_ID), {}, True),
        (AnswerState(text="x", status=None, remembered=1, undo_id=UNDO_ID), {}, False),
        (AnswerState(text="x", done=True, remembered=1, undo_id=UNDO_ID), {"last": False}, False),
        (AnswerState(text="x", done=True), {}, False),
    ],
)
def test_remembered_only_on_ended_last_part(
    state: AnswerState, kwargs: dict[str, Any], shown: bool
) -> None:
    dumped = json.dumps(_components(state, "x", **kwargs), ensure_ascii=False)
    assert (UNDO_ID in dumped) is shown
    assert ("🧠 已記住" in dumped) is shown


def test_remembered_count_without_content() -> None:
    state = AnswerState(text="x", done=True, remembered=2, undo_id=UNDO_ID)
    assert "-# 🧠 已記住 2 件事" in json.dumps(_components(state, "x"), ensure_ascii=False)


def test_finished_card_with_remembered_fits_budget() -> None:
    state = AnswerState(
        text="字",
        done=True,
        model="m" * 200,
        fallback_from="f" * 200,
        elapsed_s=999.9,
        new_conversation=True,
        incognito=True,
        plan=tuple(PlanItem("步驟" * 20, "done") for _ in range(MAX_PLAN_ITEMS + 5)),
        follow_id=FOLLOW_ID,
        remembered=3,
        undo_id=UNDO_ID,
    )
    assert within_limits(render_answer(state, "字" * CHUNK_LIMIT))


def test_learned_last_time_shows_dont_remember() -> None:
    forget = "sa:1:undo:7:20"
    state = AnswerState(text="x", done=True, learned=1, forget_id=forget)
    dumped = json.dumps(_components(state, "x"), ensure_ascii=False)
    assert "-# 🧠 我記住了" in dumped and forget in dumped and theme.FORGET_LABEL in dumped
    assert "已記住" not in dumped


def test_footer_shows_thinking_effort() -> None:
    """#115：有思考時顯示強度，例如 `DeepSeek Flash ・ 💭 高 ・ 5.0 秒`。"""
    from shield_ai.adapters.discord.ui.cards.answer import _footer

    state = AnswerState(done=True, model="DeepSeek Flash", thinking="高", elapsed_s=5.0)
    assert _footer(state) == "-# DeepSeek Flash ・ 💭 高 ・ 5.0 秒"


def test_footer_shows_billing_notice() -> None:
    text = _footer(AnswerState(text="好", done=True, model="M", notice="🪙 點數不夠\n🎉 試用中"))
    assert text == "-# M\n-# 🪙 點數不夠\n-# 🎉 試用中"


def test_sources_list_each_site_once_above_footer() -> None:
    """#597：同一個網站只列一次；括號不會讓連結提早結束；格式錯誤的網址略過。"""
    urls = (
        "https://www.bbc.com/a_(b)?q=1%20",
        "https://bbc.com/c",
        "http://[壞掉",
        "https://long.tw/" + "x" * MAX_SOURCE_URL,
    )
    state = AnswerState(text="好", done=True, model="M", sources=urls)
    texts = [c["content"] for c in _components(state, "好")[0]["components"] if "content" in c]
    assert texts == [
        "好",
        "-# 🔗 來源：[bbc.com](https://www.bbc.com/a_%28b%29?q=1%20)・long.tw",
        "-# M",
    ]


def test_many_sources_are_capped() -> None:
    urls = tuple(f"https://s{i}.tw/" for i in range(MAX_SOURCES + 3))
    dumped = str(_components(AnswerState(text="好", done=True, sources=urls), "好"))
    assert "s4.tw" in dumped and "s5.tw" not in dumped and "等 8 頁" in dumped


def test_sources_are_dropped_when_the_card_is_full() -> None:
    urls = tuple(f"https://s{i}.tw/{'x' * 150}" for i in range(MAX_SOURCES))
    state = AnswerState(text="字", done=True, model="M", sources=urls)
    full = render_answer(state, "字" * CHUNK_LIMIT)
    assert within_limits(full) and "來源" not in str(full.to_components())
    assert "來源" in str(render_answer(state, "字").to_components())
    # 還沒完成、不是最後一則時不列
    assert "來源" not in str(_components(AnswerState(text="字", sources=urls), "字"))
    assert "來源" not in str(_components(state, "字", last=False))


def _labels(state: AnswerState, body: str = "好") -> list[str]:
    row = render_answer(state, body).to_components()[0]["components"][-1]
    return [b["label"] for b in row.get("components", [])]


def test_all_sources_button_only_when_the_card_leaves_pages_out() -> None:
    """#660"""
    follow, sources = "sa:1:follow:s:1", "sa:1:sources:s:"
    state = AnswerState(text="好", done=True, follow_id=follow, sources_id=sources)
    few = replace(state, sources=("https://a.tw/1", "https://b.tw/1"))
    assert _labels(few) == ["接著問"]
    same_site = replace(state, sources=("https://a.tw/1", "https://a.tw/2"))
    assert _labels(same_site) == ["接著問", "全部來源"]
    assert _labels(replace(same_site, sources_id=None)) == ["接著問"]
    # 答案太長、放不下來源列時，兩個網站也要有按鈕
    long = tuple(f"https://s{i}.tw/{'x' * 150}" for i in range(MAX_SOURCES))
    assert _labels(replace(state, sources=long), "字" * CHUNK_LIMIT) == ["接著問", "全部來源"]


def test_all_sources_lists_every_page() -> None:
    urls = (
        "https://www.a.tw/%E6%96%B0%E8%81%9E?id=1",
        "https://a.tw/<@1>\n[x](y)",
        "https://a.tw/",
        "http://[壞掉",
    )
    [view] = render_sources(urls)
    text = view.to_components()[0]["components"][0]["content"]
    assert text.splitlines() == [
        "### 🔗 全部來源",
        "1. [a.tw/新聞?id=1](https://www.a.tw/%E6%96%B0%E8%81%9E?id=1)",
        "2. [a.tw/(@1) (x)(y)](https://a.tw/%3C@1%3E%0A%5Bx%5D%28y%29)",
        "3. [a.tw](https://a.tw/)",
    ]


def test_all_sources_are_split_into_messages() -> None:
    urls = tuple(f"https://a.tw/{i}/{'x' * 300}" for i in range(40))
    views = render_sources((*urls, "https://long.tw/" + "x" * 2000))
    assert len(views) > 1 and all(within_limits(v) for v in views)
    dumped = "".join(str(v.to_components()) for v in views)
    assert all(f"]({url})" in dumped for url in urls)
    assert "long.tw" in dumped and "(https://long.tw" not in dumped
