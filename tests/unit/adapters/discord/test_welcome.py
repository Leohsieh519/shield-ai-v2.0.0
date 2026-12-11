"""第一次使用的引導區塊與「👌 知道了」（11 §3.1、#134）。"""

import json
from typing import Any

from discord import ui
from discord.components import _component_factory

from shield_ai.adapters.discord.help import MEMORY_PAGE
from shield_ai.adapters.discord.help import open_custom_id as help_custom_id
from shield_ai.adapters.discord.settings import setup_custom_id
from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.adapters.discord.ui.cards.answer import AnswerState, render_answer
from shield_ai.adapters.discord.ui.cards.welcome import WELCOME_TEXT, dismiss_custom_id
from shield_ai.adapters.discord.welcome import DismissButton, not_owner, without_welcome


def dumped(view: ui.LayoutView) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


def done(**kwargs: Any) -> AnswerState:
    return AnswerState(text="好", status=None, done=True, model="m", follow_id="f", **kwargs)


class FakeMessage:
    """只有 `components`：用卡片送出時的 JSON 還原成 Discord 回傳的元件。"""

    def __init__(self, view: ui.LayoutView) -> None:
        self.components = [
            c for data in view.to_components() if (c := _component_factory(data)) is not None
        ]


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.edited: list[ui.LayoutView] = []

    async def send_message(self, content: str, *, ephemeral: bool = False) -> None:
        self.sent.append((content, ephemeral))

    async def edit_message(self, *, view: ui.LayoutView) -> None:
        self.edited.append(view)


class FakeInteraction:
    def __init__(self, user_id: int, message: FakeMessage) -> None:
        self.user = type("U", (), {"id": user_id})()
        self.message = message
        self.response = FakeResponse()


def test_finished_card_carries_welcome_block() -> None:
    view = render_answer(done(welcome_owner=1), "好")
    text = dumped(view)
    assert WELCOME_TEXT.splitlines()[0] in text
    assert help_custom_id(MEMORY_PAGE) in text and dismiss_custom_id(1) in text
    assert setup_custom_id() in text and "快速設定" in text
    assert within_limits(view)


def test_no_welcome_while_running_failed_or_not_first_time() -> None:
    running = AnswerState(text="好", welcome_owner=1)
    failed = AnswerState(error="壞了", welcome_owner=1)
    for state, part in ((running, "好"), (failed, ""), (done(), "好")):
        assert dismiss_custom_id(1) not in dumped(render_answer(state, part))


def test_welcome_only_on_last_part() -> None:
    first = render_answer(done(welcome_owner=1), "前半", first=True, last=False)
    assert dismiss_custom_id(1) not in dumped(first)


def test_without_welcome_keeps_the_rest_of_the_card() -> None:
    card = render_answer(done(welcome_owner=1), "答案本文")
    text = dumped(without_welcome(FakeMessage(card)))  # type: ignore[arg-type]
    assert "答案本文" in text and '"f"' in text  # 答案與「💬 接著問」都還在
    assert dismiss_custom_id(1) not in text and WELCOME_TEXT.splitlines()[0] not in text


async def test_only_asker_can_dismiss() -> None:
    message = FakeMessage(render_answer(done(welcome_owner=1), "好"))
    other = FakeInteraction(2, message)
    await DismissButton(dismiss_custom_id(1)).callback(other)  # type: ignore[arg-type]
    assert other.response.sent == [(not_owner(1), True)] and other.response.edited == []

    owner = FakeInteraction(1, message)
    await DismissButton(dismiss_custom_id(1)).callback(owner)  # type: ignore[arg-type]
    [edited] = owner.response.edited
    assert dismiss_custom_id(1) not in dumped(edited)


async def test_expired_dismiss_is_refused() -> None:
    old = dismiss_custom_id(1).replace(f"sa:{ids.VERSION}:", "sa:0:")
    message = FakeMessage(render_answer(done(welcome_owner=1), "好"))
    interaction = FakeInteraction(1, message)
    await DismissButton(old).callback(interaction)  # type: ignore[arg-type]
    assert interaction.response.sent == [(theme.EXPIRED_BUTTON, True)]
