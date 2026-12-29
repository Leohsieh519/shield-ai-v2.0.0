"""回答卡「⏹ 停止」按鈕（07 §8：檢查版本、按的人、狀態）。"""

import re
from typing import Any

import pytest

from shield_ai.adapters.discord.interactions import (
    SOURCES_GONE,
    STOP_FINISHED,
    SWITCH_TOO_LATE,
    make_sources_button,
    make_stop_button,
    make_switch_select,
    sources_custom_id,
    stop_custom_id,
    stop_not_owner,
)
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.cards.queue import switch_custom_id


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.deferred = False

    async def send_message(self, content: str, *, ephemeral: bool = False) -> None:
        self.sent.append((content, ephemeral))

    async def defer(self) -> None:
        self.deferred = True


class FakeInteraction:
    def __init__(self, user_id: int) -> None:
        self.user = type("U", (), {"id": user_id})()
        self.response = FakeResponse()


class FakeRunning:
    def __init__(self, running: set[str]) -> None:
        self.running = running
        self.stopped: list[str] = []

    async def stop(self, session_id: str) -> bool:
        if session_id not in self.running:
            return False
        self.stopped.append(session_id)
        return True


async def press(custom_id: str, user_id: int, running: FakeRunning) -> FakeInteraction:
    button_cls = make_stop_button(running.stop)
    match = re.fullmatch(button_cls.__discord_ui_compiled_template__, custom_id)  # type: ignore[attr-defined]
    assert match is not None
    button = await button_cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
    interaction = FakeInteraction(user_id)
    await button.callback(interaction)  # type: ignore[arg-type]
    return interaction


async def test_owner_stops_running_answer() -> None:
    running = FakeRunning({"abc"})
    interaction = await press(stop_custom_id("abc", 7), 7, running)
    assert running.stopped == ["abc"]
    assert interaction.response.deferred and interaction.response.sent == []


@pytest.mark.parametrize(
    ("custom_id", "user_id", "reply"),
    [
        (stop_custom_id("abc", 7), 8, stop_not_owner(7)),
        (stop_custom_id("done", 7), 7, STOP_FINISHED),
        ("sa:0:stop:abc:7", 7, theme.EXPIRED_BUTTON),
    ],
)
async def test_refusals_are_ephemeral_and_do_not_stop(
    custom_id: str, user_id: int, reply: str
) -> None:
    running = FakeRunning({"abc"})
    interaction = await press(custom_id, user_id, running)
    assert running.stopped == []
    assert interaction.response.sent == [(reply, True)]


def test_template_only_matches_stop_action() -> None:
    template: Any = make_stop_button(FakeRunning(set()).stop).__discord_ui_compiled_template__  # type: ignore[attr-defined]
    assert re.fullmatch(template, stop_custom_id("abc", 7))
    assert not re.fullmatch(template, "sa:1:ask:abc:q1=opt2")


@pytest.mark.parametrize(
    ("session", "user_id", "accepted", "reply"),
    [
        ("abc", 7, True, None),
        ("abc", 8, True, "只有提問的 <@7> 可以換模型。"),
        ("abc", 7, False, SWITCH_TOO_LATE),
    ],
)
async def test_only_the_asker_can_switch_models_in_time(
    session: str, user_id: int, accepted: bool, reply: str | None
) -> None:
    asked: list[tuple[str, str]] = []

    async def switch(session_id: str, key: str) -> bool:
        asked.append((session_id, key))
        return accepted

    cls: Any = make_switch_select(switch)
    match = re.fullmatch(cls.__discord_ui_compiled_template__, switch_custom_id(session, 7))
    select = await cls.from_custom_id(None, None, match)
    interaction: Any = FakeInteraction(user_id)
    interaction.data = {"values": ["3"]}
    await select.callback(interaction)
    assert asked == ([("abc", "3")] if user_id == 7 else [])
    assert interaction.response.sent == ([] if reply is None else [(reply, True)])
    assert interaction.response.deferred == (reply is None)


class SourcesInteraction:
    """`response` 與 `followup` 都記下 `(文字或元件, ephemeral)`。"""

    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.response = self.followup = self

    async def send_message(self, content: str = "", *, view: Any = None, ephemeral: bool) -> None:
        self.sent.append((content or str(view.to_components()), ephemeral))

    send = send_message


@pytest.mark.parametrize(
    ("custom_id", "expected"),
    [
        (sources_custom_id("abc"), "a.tw/39"),
        (sources_custom_id("gone"), SOURCES_GONE),
        ("sa:0:sources:abc:", theme.EXPIRED_BUTTON),
    ],
)
async def test_anyone_can_open_all_sources_privately(custom_id: str, expected: str) -> None:
    """#660：只靠 `custom_id` 查，bot 重啟後也能用。"""
    stored = {"abc": tuple(f"https://a.tw/{i}/{'x' * 200}" for i in range(40))}

    async def lookup(session_id: str) -> tuple[str, ...]:
        return stored.get(session_id, ())

    button_cls = make_sources_button(lookup)
    match = re.fullmatch(button_cls.__discord_ui_compiled_template__, custom_id)  # type: ignore[attr-defined]
    assert match is not None
    button = await button_cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
    interaction = SourcesInteraction()
    await button.callback(interaction)  # type: ignore[arg-type]
    assert expected in interaction.sent[-1][0]
    assert all(ephemeral for _, ephemeral in interaction.sent)
