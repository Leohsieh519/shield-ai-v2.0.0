"""排程的續期通知與「再續 30 天」按鈕（#586）。"""

import re
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from shield_ai.adapters.discord.renewal import GONE, STILL_PAUSED, make_renew_button, renewal_card
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.budget import within_limits

BY = datetime(2027, 1, 23, tzinfo=UTC)
STAMP = f"<t:{int(BY.timestamp())}:f>"


async def press(custom_id: str, renew: AsyncMock) -> Any:
    button_cls = make_renew_button(renew)
    match = re.fullmatch(button_cls.__discord_ui_compiled_template__, custom_id)  # type: ignore[attr-defined]
    assert match is not None
    button = await button_cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
    interaction = MagicMock()
    interaction.user.id = 7
    interaction.response.send_message = AsyncMock()
    await button.callback(interaction)
    return interaction.response.send_message


def test_card_quotes_every_line_and_has_the_button() -> None:
    view = renewal_card(12, "第一行\n### 第二行", BY)
    parts = list(view.walk_children())
    [text] = [c.content for c in parts if hasattr(c, "content")]
    assert "> 第一行\n> ### 第二行\n" in text and STAMP in text
    assert [c.custom_id for c in parts if hasattr(c, "custom_id")] == ["sa:1:renew:12:"]
    assert within_limits(renewal_card(12, "\n".join("a" * 250), BY))


async def test_press_renews_with_the_pressing_user() -> None:
    renew = AsyncMock(return_value=(BY, False))
    sent = await press("sa:1:renew:12:", renew)
    renew.assert_awaited_once_with(7, 12)
    sent.assert_awaited_once_with(f"✅ 已續期到 {STAMP}。", ephemeral=True)


async def test_press_says_when_the_task_is_still_paused() -> None:
    sent = await press("sa:1:renew:12:", AsyncMock(return_value=(BY, True)))
    sent.assert_awaited_once_with(f"✅ 已續期到 {STAMP}。{STILL_PAUSED}", ephemeral=True)


async def test_missing_task_and_old_button() -> None:
    renew = AsyncMock(return_value=None)
    (await press("sa:1:renew:12:", renew)).assert_awaited_once_with(GONE, ephemeral=True)
    old = AsyncMock()
    (await press("sa:0:renew:12:", old)).assert_awaited_once_with(
        theme.EXPIRED_BUTTON, ephemeral=True
    )
    old.assert_not_awaited()
