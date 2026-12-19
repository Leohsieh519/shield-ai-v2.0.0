"""`/任務` 面板與 `&任務` 的「🔒 開啟」按鈕（07 §10、11 §1.6、#290）。"""

import json
from datetime import UTC, datetime
from typing import Any

from shield_ai.adapters.discord.tasks_panel import (
    ALREADY_ENDED,
    DM_HIDDEN,
    EMPTY,
    MAX_ROWS,
    NO_CARD,
    RUNNING_STOPPED,
    STOPPED,
    TaskRow,
    TasksPanel,
    make_open_button,
    open_custom_id,
    open_prompt,
)
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.storage.sessions import PAUSED, RUNNING, WAITING

STARTED = datetime(2026, 12, 19, 2, 30, tzinfo=UTC)  # 台北 10:30


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, bool]] = []
        self.edited: list[Any] = []

    async def send_message(self, content: Any = None, *, ephemeral: bool = False) -> None:
        self.sent.append((content, ephemeral))

    async def edit_message(self, *, view: Any) -> None:
        self.edited.append(view)


class FakeInteraction:
    def __init__(self, user_id: int = 1) -> None:
        self.user = type("U", (), {"id": user_id})()
        self.response = FakeResponse()


def dumped(view: Any) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


def row(session_id: str, status: str = WAITING, **kwargs: Any) -> TaskRow:
    values: dict[str, Any] = {"question": "整理報告", "card_url": None, **kwargs}
    return TaskRow(session_id, status, values["question"], STARTED, values["card_url"])


class Tasks:
    """假的 app 層：記下誰停了什麼；停止後從清單拿掉（執行中的除外，模擬還沒做完這一步）。"""

    def __init__(self, rows: list[TaskRow], *, stop_result: bool = True) -> None:
        self.rows = rows
        self.stop_result = stop_result
        self.listed: list[tuple[int, bool]] = []
        self.stopped: list[tuple[int, str]] = []

    async def lister(self, user_id: int, dm: bool) -> list[TaskRow]:
        self.listed.append((user_id, dm))
        return list(self.rows)

    async def stopper(self, user_id: int, session_id: str) -> bool:
        self.stopped.append((user_id, session_id))
        self.rows = [r for r in self.rows if r.session_id != session_id or r.status == RUNNING]
        return self.stop_result


def stop_buttons(view: Any) -> list[Any]:
    return [c for c in view.walk_children() if "stop" in getattr(c, "custom_id", "")]


async def test_lists_rows_with_status_link_and_time() -> None:
    url = "https://discord.com/channels/7/10/99"
    tasks = Tasks([row("a", WAITING, card_url=url), row("b", PAUSED, question="*粗體*")])
    view = await TasksPanel(tasks.lister, tasks.stopper, 1, False).render()
    text = dumped(view)
    assert "（2 個）" in text and "等你回答" in text and "已暫停" in text
    assert f"[跳到卡片]({url})" in text and NO_CARD in text
    assert "12/19 10:30 開始" in text  # 台北時間
    assert "\\\\*粗體\\\\*" in text  # 問題是使用者的原文：跳脫 Markdown
    assert tasks.listed == [(1, False)]
    assert within_limits(view)


async def test_dm_task_question_hidden_outside_dm() -> None:
    tasks = Tasks([row("a", question=None)])
    assert DM_HIDDEN in dumped(await TasksPanel(tasks.lister, tasks.stopper, 1, False).render())


async def test_empty_and_long_question() -> None:
    empty = Tasks([])
    assert EMPTY in dumped(await TasksPanel(empty.lister, empty.stopper, 1, True).render())
    long = Tasks([row("a", question="字" * 200)])
    text = dumped(await TasksPanel(long.lister, long.stopper, 1, True).render())
    assert "字" * 79 + "…" in text and "字" * 80 not in text


async def test_too_many_rows_fit_message_limits() -> None:
    tasks = Tasks([row(f"s{n}", question="很長的問題" * 30) for n in range(MAX_ROWS + 3)])
    view = await TasksPanel(tasks.lister, tasks.stopper, 1, True).render()
    assert len(stop_buttons(view)) == MAX_ROWS
    assert "還有 3 個較早的任務沒有列出" in dumped(view)
    assert within_limits(view)


async def test_stop_waiting_task_rerenders_without_it() -> None:
    tasks = Tasks([row("a"), row("b")])
    view = await TasksPanel(tasks.lister, tasks.stopper, 1, True).render()
    interaction = FakeInteraction()
    await stop_buttons(view)[0].callback(interaction)
    assert tasks.stopped == [(1, "a")]
    [edited] = interaction.response.edited
    text = dumped(edited)
    assert STOPPED in text and "（1 個）" in text


async def test_stopped_running_task_is_hidden_until_it_ends() -> None:
    # 執行中的停在下一個檢查點，DB 紀錄還在：這個面板上不再列出
    tasks = Tasks([row("a", RUNNING)])
    view = await TasksPanel(tasks.lister, tasks.stopper, 1, True).render()
    interaction = FakeInteraction()
    await stop_buttons(view)[0].callback(interaction)
    text = dumped(interaction.response.edited[0])
    assert RUNNING_STOPPED in text and "（0 個）" in text


async def test_stop_refused_shows_already_ended() -> None:
    tasks = Tasks([row("a")], stop_result=False)
    view = await TasksPanel(tasks.lister, tasks.stopper, 1, True).render()
    interaction = FakeInteraction()
    await stop_buttons(view)[0].callback(interaction)
    assert ALREADY_ENDED in dumped(interaction.response.edited[0])


async def test_open_button_opens_own_panel() -> None:
    opened: list[int] = []

    async def open_panel(interaction: Any) -> None:
        opened.append(interaction.user.id)

    assert open_custom_id() in dumped(open_prompt())
    button = make_open_button(open_panel)(open_custom_id())
    await button.callback(FakeInteraction(user_id=3))  # type: ignore[arg-type]
    assert opened == [3]

    other = make_open_button(open_panel)("sa:1:tasks:memory:")
    expired = FakeInteraction()
    await other.callback(expired)  # type: ignore[arg-type]
    assert expired.response.sent == [(theme.EXPIRED_BUTTON, True)]
