"""AnswerRenderer：節流、只在內容變了才編輯、長答案拆成多則訊息（07 §1、§4.3、§5.3）。"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterable, Sequence
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import discord
import pytest
from discord import ui
from structlog.testing import capture_logs

from shield_ai.adapters.discord import renderer
from shield_ai.adapters.discord.renderer import AnswerRenderer
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.budget import CHUNK_LIMIT
from shield_ai.adapters.discord.ui.cards.answer import render_answer
from shield_ai.adapters.discord.ui.cards.queue import Queueing
from shield_ai.agent.events import (
    AgentEvent,
    ApprovalRequested,
    FileProduced,
    ModelOption,
    Option,
    PlanItem,
    PlanUpdated,
    Question,
    QuestionAsked,
    Queued,
    StateChanged,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCompleted,
    TurnFailed,
)
from shield_ai.providers.base import Usage
from shield_ai.tools.base import Risk


class FakeSink:
    def __init__(self) -> None:
        self.messages: list[str] = []
        """每則訊息目前的元件 JSON。"""
        self.sends = 0
        self.edits = 0
        self.uploads: dict[int, list[str]] = {}
        """每則訊息上傳過的附件檔名。"""
        self.after: list[int | None] = []
        """每則訊息接在哪一則後面。"""

    async def send(
        self, view: ui.LayoutView, *, files: Sequence[discord.File] = (), after: int | None = None
    ) -> int:
        self.sends += 1
        self.after.append(after)
        self.messages.append(_dump(view))
        self._upload(len(self.messages) - 1, files)
        return len(self.messages) - 1

    async def edit(
        self, handle: int, view: ui.LayoutView, *, files: Sequence[discord.File] = ()
    ) -> None:
        self.edits += 1
        self.messages[handle] = _dump(view)
        self._upload(handle, files)

    def _upload(self, handle: int, files: Sequence[discord.File]) -> None:
        if files:
            self.uploads.setdefault(handle, []).extend(f.filename for f in files)


def _dump(view: ui.LayoutView) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)  # type: ignore[no-untyped-call]


def _texts(message: str) -> list[str]:
    (container,) = json.loads(message)
    return [c["content"] for c in container["components"] if c["type"] == 10]


async def _events(items: Iterable[AgentEvent], delay: float = 0) -> AsyncIterator[AgentEvent]:
    for item in items:
        if delay:
            await asyncio.sleep(delay)
        yield item


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        self.now += 1.5
        return self.now


async def test_streams_and_finishes_with_footer() -> None:
    sink = FakeSink()
    events = [
        TextDelta("明天"),
        TextDelta("晴。"),
        TurnCompleted(text="明天晴。", model="deepseek-chat"),
    ]
    clock = FakeClock()
    state = await AnswerRenderer(sink, clock=clock).run(_events(events))
    assert state.done
    assert sink.sends == 1
    assert _texts(sink.messages[0]) == ["明天晴。", "-# deepseek-chat ・ 1.5 秒"]


async def test_new_conversation_footer() -> None:
    sink = FakeSink()
    events = [TurnCompleted(text="明天晴。", model="deepseek-chat", new_conversation=True)]
    await AnswerRenderer(sink, clock=FakeClock()).run(_events(events))
    assert _texts(sink.messages[0]) == ["明天晴。", "-# deepseek-chat ・ 1.5 秒 ・ 🆕 新對話"]


async def test_saved_sources_add_a_button_to_the_card() -> None:
    pages = ("https://a.tw/1", "https://a.tw/2")
    events = [TurnCompleted(text="明天晴。", model="m", sources=pages, sources_id="abc")]
    sink = FakeSink()
    await AnswerRenderer(sink, clock=FakeClock()).run(_events(events))
    assert "sa:1:sources:abc:" in sink.messages[0]


async def test_recalled_memories_add_a_button_for_the_asker() -> None:
    """#734：卡片上只有編號；沒有帶入記憶、或不知道是誰問的時候沒有按鈕。"""
    used = TurnCompleted(text="明天晴。", model="m", memories=(3, 12))
    none = TurnCompleted(text="明天晴。", model="m")
    for event, asker, shown in (
        (used, ("s", 7), True),
        (none, ("s", 7), False),
        (used, None, False),
    ):
        sink = FakeSink()
        await AnswerRenderer(sink, clock=FakeClock(), asker=asker).run(_events([event]))
        assert ("sa:1:memories:7:12-3" in sink.messages[0]) is shown
        assert ("參考的記憶" in sink.messages[0]) is shown


async def test_fast_deltas_are_throttled() -> None:
    sink = FakeSink()
    deltas: list[AgentEvent] = [TextDelta(str(i)) for i in range(50)]
    events = [*deltas, TurnCompleted(text="", model="m")]
    # 50 個片段花約 0.25 秒送完，間隔 0.1 秒：最多 2–3 次中途編輯 + 1 次結束編輯。
    await AnswerRenderer(sink, interval_s=0.1).run(_events(events, delay=0.005))
    assert sink.sends == 1
    assert 1 <= sink.edits <= 5
    assert _texts(sink.messages[0])[0] == "".join(str(i) for i in range(50))


async def test_unchanged_content_is_not_edited() -> None:
    sink = FakeSink()
    events: list[AgentEvent] = [TextDelta("") for _ in range(5)]
    events.append(TextDelta(""))
    await AnswerRenderer(sink, interval_s=0.01).run(_events(events, delay=0.02))
    # 沒有任何內容改變：只有第一次送出，結束時的用時不會顯示（沒有完成也沒有失敗）。
    assert (sink.sends, sink.edits) == (1, 0)


async def test_tool_status_shows_while_tool_runs() -> None:
    sink = FakeSink()
    seen: list[list[str]] = []

    async def events() -> AsyncIterator[AgentEvent]:
        yield ToolCallStarted("c1", "web_search", {"query": "<惡意參數>"})
        await asyncio.sleep(0.1)  # 工具執行中：計時器要把狀態行送出去
        seen.append(_texts(sink.messages[0]))
        yield ToolCallFinished("c1", "web_search", ok=True)
        yield TextDelta("結果")
        yield TurnCompleted(text="結果", model="m")

    await AnswerRenderer(sink, interval_s=0.02).run(events())
    assert seen == [["-# 🔎 使用 web_search…"]]
    assert "惡意參數" not in "".join(sink.messages)


async def test_long_answer_is_split_into_messages() -> None:
    sink = FakeSink()
    paragraphs = [f"第{i}段" + "字" * 900 for i in range(10)]
    full = "\n\n".join(paragraphs)
    events = [TextDelta(p + "\n\n") for p in paragraphs[:-1]]
    events.append(TextDelta(paragraphs[-1]))
    events.append(TurnCompleted(text=full, model="m"))
    await AnswerRenderer(sink, interval_s=0.01).run(_events(events, delay=0.005))

    assert len(sink.messages) > 2
    bodies = [_texts(m)[0] for m in sink.messages]
    assert "".join(bodies) == full
    assert all(len(b) <= CHUNK_LIMIT for b in bodies)
    assert all(theme.CURSOR not in m for m in sink.messages)
    assert all("-# m ・" not in m for m in sink.messages[:-1])
    assert "-# m ・" in sink.messages[-1]


async def test_failure_shows_reason_and_removes_cursor() -> None:
    sink = FakeSink()
    events = [TextDelta("查到一半"), TurnFailed("模型暫時無法使用", retryable=True)]
    state = await AnswerRenderer(sink).run(_events(events))
    assert state.error == "模型暫時無法使用"
    texts = _texts(sink.messages[0])
    assert texts[:2] == ["查到一半", "❌ 模型暫時無法使用"]
    assert theme.CURSOR not in "".join(texts)
    assert json.loads(sink.messages[0])[0]["accent_color"] == theme.RED


async def test_stops_reading_after_terminal_event() -> None:
    sink = FakeSink()
    events: list[AgentEvent] = [TurnCompleted(text="完成", model="m"), TextDelta("不該出現")]
    state = await AnswerRenderer(sink).run(_events(events))
    assert state.text == "完成"


def _http_error(cls: type[discord.HTTPException], status: int) -> discord.HTTPException:
    return cls(MagicMock(status=status, reason="x"), "error")


class FailingSink(FakeSink):
    def __init__(self, error: Exception, *, times: int = 1_000) -> None:
        super().__init__()
        self.error = error
        self.failures_left = times

    async def edit(
        self, handle: int, view: ui.LayoutView, *, files: Sequence[discord.File] = ()
    ) -> None:
        if self.failures_left:
            self.failures_left -= 1
            raise self.error
        await super().edit(handle, view, files=files)


async def test_deleted_card_stops_reading_events() -> None:
    sink = FailingSink(_http_error(discord.NotFound, 404))
    read: list[int] = []
    closed = False

    async def events() -> AsyncIterator[AgentEvent]:
        nonlocal closed
        try:
            for i in range(100):
                read.append(i)
                yield TextDelta(str(i))
                await asyncio.sleep(0.01)
            yield TurnCompleted(text="", model="m")
        finally:
            closed = True

    state = await AnswerRenderer(sink, interval_s=0.02).run(events())
    assert state.deleted
    assert len(read) < 20  # 卡片被刪掉後就不再讀取，Agent 不會跑完整個回合
    assert closed  # aclosing：generator 立刻被關閉


async def test_transient_error_is_retried() -> None:
    sink = FailingSink(_http_error(discord.HTTPException, 503), times=1)
    events: list[AgentEvent] = [TextDelta("好"), TurnCompleted(text="好", model="m")]
    state = await AnswerRenderer(sink, interval_s=0.02).run(_events(events, delay=0.05))
    assert not state.deleted
    await asyncio.sleep(0)
    assert _texts(sink.messages[0])[0] == "好"


@pytest.mark.parametrize(
    "error",
    [_http_error(discord.HTTPException, 503), aiohttp.ServerDisconnectedError()],
)
async def test_failed_last_update_is_retried(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(renderer, "FINAL_RETRY_S", (0.0, 0.0))
    # 沒有定時更新：失敗的就是回答結束後的那一次
    sink = FailingSink(error, times=2)
    events: list[AgentEvent] = [TurnCompleted(text="完整答案", model="m")]
    state = await AnswerRenderer(sink, interval_s=60).run(_events(events))
    assert state.done
    assert _texts(sink.messages[0])[0] == "完整答案"


async def test_status_stays_until_all_parallel_tools_finish() -> None:
    sink = FakeSink()
    renderer = AnswerRenderer(sink)
    renderer._apply(ToolCallStarted("a", "web_search", {}))
    renderer._apply(ToolCallStarted("b", "fetch_url", {}))
    renderer._apply(ToolCallFinished("a", "web_search", ok=True))
    assert renderer.state.status is not None
    renderer._apply(ToolCallFinished("b", "fetch_url", ok=True))
    assert renderer.state.status == "💭 整理結果中…"


ASKED = QuestionAsked(
    (Question("period", "要哪段期間？", "single", (Option("全年"), Option("下半年"))),),
    reason="資料很多",
)


async def test_question_adds_purple_block_to_same_card() -> None:
    sink = FakeSink()
    state = await AnswerRenderer(sink, stop_id="stop", asker=("s" * 32, 7)).run(
        _events([TextDelta("我先確認一下。"), ASKED])
    )
    assert state.asking is not None and sink.sends == 1
    question, *_ = json.loads(sink.messages[0])[1:]
    assert question["accent_color"] == theme.QUESTION_COLOR
    assert "⏹" not in sink.messages[0]  # 等待回答時沒有在跑，不放停止鈕
    assert f"sa:1:ask:{'s' * 32}:7_0_1" in sink.messages[0]


@pytest.mark.parametrize("before", [[], [TextDelta("\n\n")]])
@pytest.mark.parametrize("waiting", ["ask", "approval"])
async def test_waiting_without_text_has_no_empty_container(
    before: list[AgentEvent], waiting: str
) -> None:
    """#655：開著輸出審查時本文還沒放上卡片；空的 Container 會讓 Discord 回 400，卡片停在思考中。"""
    sink = FakeSink()
    event = ASKED if waiting == "ask" else APPROVAL
    await AnswerRenderer(sink, stop_id="stop", asker=("s" * 32, 7)).run(_events([*before, event]))
    [block] = json.loads(sink.messages[0])
    color = theme.QUESTION_COLOR if waiting == "ask" else theme.APPROVAL_COLOR
    assert block["accent_color"] == color and block["components"]


async def test_rejected_fields_are_logged_without_content() -> None:
    body = {
        "code": 50035,
        "message": "Invalid Form Body",
        "errors": {"components": {"0": {"components": {"_errors": [{"message": "祕密內容"}]}}}},
    }
    error = discord.HTTPException(MagicMock(status=400, reason="x"), body)
    sink = FailingSink(error, times=1)
    with capture_logs() as logs:
        await AnswerRenderer(sink, interval_s=0.02).run(
            _events([TextDelta("好"), TurnCompleted(text="好", model="m")], delay=0.05)
        )
    [entry] = [e for e in logs if e["event"] == "更新回答卡失敗"]
    assert entry["fields"] == "components.0.components" and "祕密內容" not in str(entry)


async def test_question_without_asker_shows_error() -> None:
    sink = FakeSink()
    state = await AnswerRenderer(sink).run(_events([ASKED]))
    assert state.asking is None and state.error is not None


APPROVAL = ApprovalRequested("c1", "code_exec", '{"code": "1+1"}', Risk.DANGEROUS, "算一下")


async def test_approval_adds_orange_block_to_same_card() -> None:
    sink = FakeSink()
    state = await AnswerRenderer(sink, stop_id="stop", asker=("s" * 32, 7)).run(
        _events([TextDelta("我要先執行程式。"), APPROVAL, TextDelta("不會畫到")])
    )
    assert state.approving is not None and sink.sends == 1
    assert "不會畫到" not in state.text  # 等待核准時停止讀取
    approval = json.loads(sink.messages[0])[1]
    assert approval["accent_color"] == theme.APPROVAL_COLOR
    assert "⏹" not in sink.messages[0]
    for decision in ("once", "session", "deny"):
        assert f"sa:1:approve:{'s' * 32}:{decision}" in sink.messages[0]


async def test_approval_without_asker_shows_error() -> None:
    sink = FakeSink()
    state = await AnswerRenderer(sink).run(_events([APPROVAL]))
    assert state.approving is None and state.error is not None


async def test_resume_edits_existing_card_with_answered_line() -> None:
    sink = FakeSink()
    await AnswerRenderer(sink, asker=("s" * 32, 7)).run(_events([ASKED]))
    renderer = AnswerRenderer(sink, handles=[0], answered="✔ 要哪段期間？：全年")
    await renderer.run(_events([TextDelta("全年"), TurnCompleted(text="全年", model="m")]))
    assert (sink.sends, len(sink.messages)) == (1, 1)
    assert len(json.loads(sink.messages[0])) == 1  # 提問區塊收掉
    assert _texts(sink.messages[0])[:2] == ["-# ✔ 要哪段期間？：全年", "全年"]


def _components(message: str) -> list[dict[str, object]]:
    (container,) = json.loads(message)
    return container["components"]  # type: ignore[no-any-return]


async def test_files_are_attached_when_the_answer_completes() -> None:
    sink = FakeSink()
    events = [
        FileProduced("old.md", data=b"v1"),
        FileProduced("report.md", data=b"# hi"),
        FileProduced("old.md", data=b"v2"),  # 同名：後面的取代前面的
        FileProduced("cat.png", url="https://cdn.example.com/cat.png"),
        TextDelta("檔案在下面。"),
        TurnCompleted(text="檔案在下面。", model="m"),
    ]
    state = await AnswerRenderer(sink, clock=FakeClock()).run(_events(events))
    assert [f.name for f in state.files] == ["report.md", "old.md", "cat.png"]
    types = [c["type"] for c in _components(sink.messages[0])]
    # 答案 → 圖片（MediaGallery 12）→ 檔案（File 13）→ 頁尾
    assert types == [10, 12, 13, 13, 10]
    files = [c for c in _components(sink.messages[0]) if c["type"] == 13]
    assert [f["file"] for f in files] == [  # type: ignore[index]
        {"url": "attachment://report.md"},
        {"url": "attachment://old.md"},
    ]
    gallery = next(c for c in _components(sink.messages[0]) if c["type"] == 12)
    assert gallery["items"][0]["media"]["url"] == "https://cdn.example.com/cat.png"  # type: ignore[index]
    # 圖片用網址，不上傳；文字檔上傳一次
    assert sink.uploads == {0: ["report.md", "old.md"]}


async def test_files_go_on_the_last_part_of_a_long_answer() -> None:
    sink = FakeSink()
    long = "字" * (CHUNK_LIMIT + 10)
    events = [FileProduced("a.txt", data=b"x"), TurnCompleted(text=long, model="m")]
    await AnswerRenderer(sink, clock=FakeClock()).run(_events(events))
    assert len(sink.messages) == 2
    assert sink.uploads == {1: ["a.txt"]}
    assert '"attachment://a.txt"' in sink.messages[1]
    assert "attachment://" not in sink.messages[0]


async def test_files_are_not_attached_when_the_turn_fails() -> None:
    sink = FakeSink()
    events = [FileProduced("a.txt", data=b"x"), TurnFailed("已停止")]
    await AnswerRenderer(sink, clock=FakeClock()).run(_events(events))
    assert sink.uploads == {}
    assert "attachment://" not in sink.messages[0]


async def test_at_most_ten_files_are_attached() -> None:
    sink = FakeSink()
    events: list[AgentEvent] = [FileProduced(f"f{i}.txt", data=b"x") for i in range(12)]
    events.append(TurnCompleted(text="好了", model="m"))
    await AnswerRenderer(sink, clock=FakeClock()).run(_events(events))
    assert len(sink.uploads[0]) == 10
    assert "-# 還有 2 個檔案沒有附上" in _texts(sink.messages[0])


@pytest.mark.parametrize(
    ("effort", "reasoning_tokens", "label"),
    [
        ("high", 120, "高"),
        ("medium", 5, "中"),
        ("high", 0, None),
        (None, 7, "思考"),
        ("none", 3, "最低"),
    ],
)
def test_thinking_label(effort: Any, reasoning_tokens: int, label: str | None) -> None:
    """#115：這回合真的有思考（`reasoning_tokens > 0`）才在 footer 顯示強度。"""
    from shield_ai.adapters.discord.renderer import thinking

    done = TurnCompleted("好", model="M", effort=effort, usage=Usage(1, 1, 0, reasoning_tokens))
    assert thinking(done) == label


# ── 任務卡（#259）──


async def test_pause_ends_card_with_continue_button() -> None:
    sink = FakeSink()
    renderer = AnswerRenderer(sink, stop_id="sa:1:stop:s1:7")
    renderer.state.task_id = "s1"
    events: list[AgentEvent] = [
        PlanUpdated((PlanItem("查資料", "in_progress"),)),
        ToolCallStarted("c1", "web_search", {}),
        ToolCallFinished("c1", "web_search", ok=True),
        StateChanged("paused"),
        TextDelta("不該顯示"),
    ]
    state = await renderer.run(_events(events))
    assert state.paused and not state.done
    texts = _texts(sink.messages[0])
    assert texts[0] == "### ⏸ 已暫停" and "⏸ 已暫停。按「繼續」接著做。" in texts
    assert "不該顯示" not in sink.messages[0]  # 暫停後不再讀事件
    assert "sa:1:task:s1:proceed" in sink.messages[0]


async def test_activity_keeps_last_three_tools() -> None:
    renderer = AnswerRenderer(FakeSink())
    names = ["a", "b", "c", "d"]
    events: list[AgentEvent] = [ToolCallStarted(f"c{n}", n, {}) for n in names]
    await renderer.run(_events([*events, TurnCompleted(text="好", model="m")]))
    assert renderer.state.activity == tuple(f"🔎 使用 {n}…" for n in names[1:])


async def test_limit_is_marked_in_footer() -> None:
    sink = FakeSink()
    events = [StateChanged("limit"), TurnCompleted(text="目前的結果", model="m")]
    await AnswerRenderer(sink, clock=FakeClock()).run(_events(events))
    assert "⚠️ 已達步數上限" in _texts(sink.messages[0])[-1]


async def test_running_task_card_shows_tool_calls_and_elapsed() -> None:
    sink = FakeSink()
    clock = FakeClock()
    renderer = AnswerRenderer(sink, clock=clock, interval_s=0)
    events: list[AgentEvent] = [
        PlanUpdated((PlanItem("查資料", "in_progress"),)),
        ToolCallStarted("c1", "web_search", {}),
        ToolCallFinished("c1", "web_search", ok=True),
        ToolCallStarted("c2", "web_search", {}),
        StateChanged("paused"),
    ]
    seen: list[str] = []
    original = sink.edit

    async def edit(handle: int, view: Any, **kwargs: Any) -> None:
        await original(handle, view, **kwargs)
        seen.append(sink.messages[handle])

    sink.edit = edit  # type: ignore[method-assign]
    state = await renderer.run(_events(events, delay=0.01))
    assert state.tool_calls == 2
    assert any("用了 2 次工具 ・ 已" in m for m in seen)  # 進行中的卡片
    assert "次工具" not in sink.messages[0]  # 暫停後不顯示進度


async def test_researcher_activity_on_task_card() -> None:
    sink = FakeSink()
    events: list[AgentEvent] = [
        PlanUpdated((PlanItem("研究", "in_progress"),)),
        ToolCallStarted("d", "delegate", {}),
        ToolCallStarted("d:s", "researcher › web_search", {"query": "私密"}),
        ToolCallFinished("d:s", "researcher › web_search", ok=True),
        ToolCallStarted("d:f", "researcher › fetch_url", {}),
    ]
    state = await AnswerRenderer(sink).run(_events(events))
    assert state.tool_calls == 3
    assert "研究員 › 網路搜尋" in sink.messages[0]
    assert "研究員 › 讀取連結" in sink.messages[0]
    assert "私密" not in sink.messages[0]


async def test_finishing_while_a_part_is_being_sent_does_not_send_it_twice() -> None:
    """長答案的第二則正在送出時回合剛好完成：Discord 已經收到，不能再發一次。"""

    class SlowSink(FakeSink):
        def __init__(self) -> None:
            super().__init__()
            self.sending = asyncio.Event()

        async def send(
            self,
            view: ui.LayoutView,
            *,
            files: Sequence[discord.File] = (),
            after: int | None = None,
        ) -> int:
            handle = await super().send(view, files=files, after=after)
            if handle == 1:
                self.sending.set()
                await asyncio.sleep(0.02)  # 訊息已經建立，回應還沒回來
            return handle

    sink = SlowSink()
    text = "\n\n".join(f"第 {i} 段" + "字" * 500 for i in range(10))

    async def events() -> AsyncIterator[AgentEvent]:
        yield TextDelta(text)
        await sink.sending.wait()
        yield TurnCompleted(text=text, model="deepseek-chat")

    state = await AnswerRenderer(sink, interval_s=0.001).run(events())
    assert state.done
    assert sink.sends == len(sink.messages) == 2
    assert sink.after == [None, 0]  # 第二則接在第一則後面（#608）
    assert "deepseek-chat" in sink.messages[-1]


async def test_queue_line_shows_place_and_disappears() -> None:
    renderer = AnswerRenderer(FakeSink())
    shown = []
    for event in (Queued(3), Queued(1), Queued(0)):
        renderer._apply(event)
        shown.append(renderer.state.status)
    assert shown == ["⏳ 排隊中，前面還有 2 個", "⏳ 排隊中，下一個就是你", "💭 思考中…"]
    renderer._apply(TextDelta("先查一下"))
    renderer._apply(Queued(0))  # 已經有文字時不再顯示「思考中」
    assert renderer.state.status is None


async def test_switch_menu_is_only_there_while_queued() -> None:
    options = (ModelOption("3", "deepseek/DeepSeek Flash", "這次扣 2 點"),)
    renderer = AnswerRenderer(FakeSink(), stop_id="stop", asker=("s" * 32, 7))
    renderer._apply(Queued(2, "可以換一家的模型。", options))
    card = _dump(render_answer(renderer.state, ""))
    assert _texts(card) == ["-# ⏳ 排隊中，前面還有 1 個", "-# 可以換一家的模型。"]
    assert "deepseek/DeepSeek Flash" in card and "這次扣 2 點" in card
    assert f"sa:1:switch:{'s' * 32}:7" in card and '"stop"' in card  # 停止鈕還在
    for event in (Queued(0), TurnFailed("已停止")):
        renderer.state.queue = Queueing(Queued(2, "x", options), "s" * 32, 7)
        renderer._apply(event)
        assert "sa:1:switch" not in _dump(render_answer(renderer.state, ""))
