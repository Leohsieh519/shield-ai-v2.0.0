"""`/admin`「⚙️ 系統」頁查詢一次回答的用量（#681）。"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import discord
import pytest
from discord.components import _component_factory

from shield_ai.adapters.discord.admin import DENIED, TurnUsageModal
from shield_ai.adapters.discord.branch import follow_custom_id
from shield_ai.adapters.discord.turn_usage import (
    BAD_LINK,
    MAX_LINES,
    NO_USAGE,
    NOT_A_CARD,
    UNREADABLE,
    parse_link,
    session_of,
    usage_text,
)
from shield_ai.adapters.discord.ui.cards.answer import AnswerState, render_answer
from shield_ai.adapters.discord.ui.cards.task_controls import task_custom_id
from shield_ai.control.access import Role
from shield_ai.storage.usage import UsageRecord, UsageRepo

NOW = datetime(2026, 12, 29, 4, 0, tzinfo=UTC)  # 台灣時間 12:00
BOT = 999
LINK = "https://discord.com/channels/1/20/30"
MODEL = UsageRecord(7, 1, "s1", "deepseek-chat", "chat", 1200, 300, 800, 0, 0.0012, NOW, points=10)
TOOL = UsageRecord(7, 1, "s1", "web_search", "tool", 0, 0, 0, 0, 0.0, NOW, points=1)


def card(state: AnswerState, author: int = BOT) -> Any:
    payload = render_answer(state, state.text).to_components()  # type: ignore[no-untyped-call]
    return SimpleNamespace(
        author=SimpleNamespace(id=author),
        components=[_component_factory(d) for d in payload],
        created_at=NOW + timedelta(seconds=30),
    )


DONE = AnswerState(text="答案", status=None, done=True, follow_id=follow_custom_id("s1", 7))


@pytest.mark.parametrize(
    ("text", "found"),
    [
        (LINK, (20, 30)),
        (" https://ptb.discord.com/channels/@me/20/30 ", (20, 30)),
        ("https://discord.com/channels/1/20", None),
        ("https://evil.com/channels/1/20/30", None),
        ("30", None),
    ],
)
def test_parse_link(text: str, found: tuple[int, int] | None) -> None:
    assert parse_link(text) == found


def test_session_of_answer_cards() -> None:
    assert session_of(card(DONE)) == "s1"
    assert session_of(card(replace(DONE, follow_id=None))) is None


def test_usage_text_has_totals_and_every_call() -> None:
    text = usage_text([MODEL, TOOL, replace(MODEL, purpose="memory", points=None)])
    assert "呼叫模型 2 次、工具 1 次，輸入 2,400、輸出 600 token，$0.0024，扣 1.1 點" in text
    assert "`12:00:00` 🤖 `deepseek-chat`（回答）：輸入 1,200（快取 800）、輸出 300" in text
    assert "🔧 `web_search`，扣 0.1 點" in text and "（擷取記憶）" in text


def test_usage_text_fits_in_one_message() -> None:
    long = replace(MODEL, model="m" * 200, input_tokens=10**7, output_tokens=10**7)
    text = usage_text([long] * (MAX_LINES + 5))
    assert "還有 5 筆沒有列出" in text and "呼叫模型 30 次" in text
    assert len(text) < 4000


async def ask(
    usage: UsageRepo, link: str, message: Any = None, *, role: Role = Role.DEVELOPER
) -> Any:
    async def fetch(message_id: int) -> Any:
        assert message_id == 30
        if message is None:
            raise discord.NotFound(MagicMock(status=404, reason="x"), "Unknown Message")
        return message

    async def role_for(user_id: int) -> Role:
        return role

    interaction = MagicMock()
    interaction.user.id = 5
    interaction.client.user.id = BOT
    interaction.client.is_owner = _no
    interaction.client.get_partial_messageable.return_value.fetch_message = fetch
    for name in ("defer", "send_message"):
        setattr(interaction.response, name, _Recorder())
    interaction.edit_original_response = _Recorder()
    board = SimpleNamespace(turn=usage.of_session)
    panel = SimpleNamespace(
        home=SimpleNamespace(access=SimpleNamespace(role=role_for), board=board)
    )
    modal = TurnUsageModal(panel)  # type: ignore[arg-type]
    modal.link._value = link
    if await modal.interaction_check(interaction):
        await modal.on_submit(interaction)
    if interaction.edit_original_response.calls:
        assert interaction.response.defer.calls == [((), {"ephemeral": True, "thinking": True})]
        view = interaction.edit_original_response.calls[0][1]["view"]
        return "\n".join(c.content for c in view.walk_children() if hasattr(c, "content"))
    [(args, kwargs)] = interaction.response.send_message.calls
    assert kwargs == {"ephemeral": True}
    return args[0]


async def _no(user: Any) -> bool:
    return False


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append((args, kwargs))


async def test_shows_only_that_answer(usage_repo: UsageRepo) -> None:
    await usage_repo.add(MODEL)
    await usage_repo.add(TOOL)
    await usage_repo.add(replace(MODEL, session_id="s2", model="other"))
    text = await ask(usage_repo, LINK, card(DONE))
    assert "`deepseek-chat`" in text and "`web_search`" in text and "other" not in text
    assert "答案" not in text


async def test_explains_what_cannot_be_found(usage_repo: UsageRepo) -> None:
    assert await ask(usage_repo, "不是連結") == BAD_LINK
    assert await ask(usage_repo, LINK) == UNREADABLE
    assert await ask(usage_repo, LINK, card(DONE)) == NO_USAGE
    # 別的 bot 可以放一樣格式的按鈕
    assert await ask(usage_repo, LINK, card(DONE, author=1)) == NOT_A_CARD


async def test_only_developers(usage_repo: UsageRepo) -> None:
    await usage_repo.add(MODEL)
    assert await ask(usage_repo, LINK, card(DONE), role=Role.USER) == DENIED


def test_task_card_buttons_also_work() -> None:
    row = discord.ui.ActionRow[discord.ui.LayoutView](
        discord.ui.Button(label="暫停", custom_id=task_custom_id("s9", "pause"))
    )
    message = SimpleNamespace(components=[_component_factory(row.to_component_dict())])
    assert session_of(message) == "s9"  # type: ignore[arg-type]
