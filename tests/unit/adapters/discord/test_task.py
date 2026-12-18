"""暫停卡片與「▶ 繼續」「⏹ 停止」按鈕（#255）。"""

import re
from typing import Any

from discord import ui

from shield_ai.adapters.discord.task import (
    PAUSED_NOTICE,
    PROCEED,
    STOP,
    make_task_button,
    render_paused,
    task_custom_id,
)
from shield_ai.adapters.discord.ui import theme
from shield_ai.agent.events import PlanItem


def walk(item: Any) -> list[Any]:
    children = list(getattr(item, "children", []))
    return [item, *(c for child in children for c in walk(child))]


def test_paused_card_shows_plan_notice_and_buttons() -> None:
    view = render_paused("abc", (PlanItem("查資料", "done"), PlanItem("寫報告", "in_progress")))
    items = [i for child in view.children for i in walk(child)]
    texts = [i.content for i in items if isinstance(i, ui.TextDisplay)]
    assert any("寫報告" in t for t in texts) and PAUSED_NOTICE in texts
    buttons = [i.custom_id for i in items if isinstance(i, ui.Button)]
    assert buttons == ["sa:1:task:abc:proceed", "sa:1:task:abc:stop"]


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []

    async def send_message(self, content: str, *, ephemeral: bool = False) -> None:
        self.sent.append((content, ephemeral))


class FakeInteraction:
    def __init__(self) -> None:
        self.response = FakeResponse()


async def press(custom_id: str) -> tuple[list[tuple[str, str]], FakeInteraction]:
    calls: list[tuple[str, str]] = []

    async def handle(interaction: Any, session_id: str, action: str) -> None:
        calls.append((session_id, action))

    button_cls = make_task_button(handle)
    match = re.fullmatch(button_cls.__discord_ui_compiled_template__, custom_id)  # type: ignore[attr-defined]
    assert match is not None
    button = await button_cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
    interaction = FakeInteraction()
    await button.callback(interaction)  # type: ignore[arg-type]
    return calls, interaction


async def test_button_passes_session_and_action() -> None:
    assert (await press(task_custom_id("abc", PROCEED)))[0] == [("abc", PROCEED)]
    assert (await press(task_custom_id("abc", STOP)))[0] == [("abc", STOP)]


async def test_old_or_unknown_buttons_are_expired() -> None:
    for custom_id in ("sa:0:task:abc:proceed", "sa:1:task:abc:more"):
        calls, interaction = await press(custom_id)
        assert calls == [] and interaction.response.sent == [(theme.EXPIRED_BUTTON, True)]
