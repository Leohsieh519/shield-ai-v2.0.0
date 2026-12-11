"""回答卡「🧠 已記住」旁的「↩️ 復原」（10 §4.1、#137）。"""

import re
from collections.abc import Sequence

import pytest

from shield_ai.adapters.discord.memory import (
    ALREADY_UNDONE,
    UNDONE,
    make_undo_button,
    undo_custom_id,
    undo_not_owner,
)
from shield_ai.adapters.discord.ui import ids, theme


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []

    async def send_message(self, content: str, *, ephemeral: bool = False) -> None:
        self.sent.append((content, ephemeral))


class FakeInteraction:
    def __init__(self, user_id: int) -> None:
        self.user = type("U", (), {"id": user_id})()
        self.response = FakeResponse()


class FakeStore:
    def __init__(self, ids: set[int]) -> None:
        self.ids = ids
        self.calls: list[tuple[int, list[int]]] = []

    async def undo(self, user_id: int, memory_ids: Sequence[int]) -> int:
        self.calls.append((user_id, list(memory_ids)))
        done = self.ids & set(memory_ids)
        self.ids -= done
        return len(done)


async def press(custom_id: str, user_id: int, store: FakeStore) -> FakeInteraction:
    button_cls = make_undo_button(store.undo)
    match = re.fullmatch(button_cls.__discord_ui_compiled_template__, custom_id)  # type: ignore[attr-defined]
    assert match is not None
    button = await button_cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
    interaction = FakeInteraction(user_id)
    await button.callback(interaction)  # type: ignore[arg-type]
    return interaction


async def test_owner_undoes_once() -> None:
    store = FakeStore({12, 13})
    first = await press(undo_custom_id(7, [12, 13]), 7, store)
    assert store.calls == [(7, [12, 13])] and store.ids == set()
    assert first.response.sent == [(UNDONE, True)]
    again = await press(undo_custom_id(7, [12, 13]), 7, store)
    assert again.response.sent == [(ALREADY_UNDONE, True)]


@pytest.mark.parametrize(
    ("custom_id", "reply"),
    [(undo_custom_id(7, [12]), undo_not_owner(7)), ("sa:0:undo:8:12", theme.EXPIRED_BUTTON)],
)
async def test_refusals_do_not_touch_memory(custom_id: str, reply: str) -> None:
    store = FakeStore({12})
    interaction = await press(custom_id, 8, store)
    assert store.calls == [] and interaction.response.sent == [(reply, True)]


def test_custom_id_keeps_within_limit() -> None:
    custom_id = undo_custom_id(9 * 10**18, list(range(10**6, 10**6 + 50)))
    assert len(custom_id) <= ids.MAX_LENGTH
    parsed = ids.decode(custom_id)
    assert parsed is not None and parsed.param.startswith("1000000-1000001")
