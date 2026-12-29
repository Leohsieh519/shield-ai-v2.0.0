"""排程的續期通知與「再續 30 天」按鈕（01 §5.10、#586）。

按鈕 `sa:1:renew:{任務編號}:`：是不是本人的由資料庫的條件檢查，bot 重啟後照樣能按。
"""

import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme

RENEW = "renew"
GONE = "找不到這個任務，可能已經取消了。"

STILL_PAUSED = "\n⏸️ 這個任務目前還是暫停的，要執行請到 `/任務` 按「繼續」。"

RenewHandler = Callable[[int, int], Awaitable[tuple[datetime, bool] | None]]
"""`(按的人, 任務編號)` → 新的期限、是不是還暫停著；不是他的或已經刪除時是 None。"""


def renewal_card(task_id: int, prompt: str, renew_by: datetime) -> ui.LayoutView:
    quoted = "\n".join(f"> {row}" for row in prompt.splitlines())
    view = ui.LayoutView(timeout=None)
    view.add_item(
        ui.Container(
            ui.TextDisplay(
                f"### 🔁 這個任務還需要嗎？\n{quoted}\n"
                f"{discord.utils.format_dt(renew_by, 'f')} 之前沒有續期就會暫停；"
                "暫停後按這顆按鈕一樣可以恢復。"
            ),
            ui.ActionRow[ui.LayoutView](
                ui.Button(
                    style=discord.ButtonStyle.success,
                    label="🔁 再續 30 天",
                    custom_id=ids.encode(RENEW, str(task_id)),
                )
            ),
            accent_color=theme.ANSWER_COLOR,
        )
    )
    return view


_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(RENEW))


def make_renew_button(renew: RenewHandler) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class RenewButton(ui.DynamicItem[ui.Button[Any]], template=_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Button(label="再續 30 天", custom_id=custom_id))
            parsed = ids.decode(custom_id)
            assert parsed is not None  # template 已保證格式正確
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "RenewButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            renewed = await renew(interaction.user.id, int(self.parsed.session_id))
            text = GONE
            if renewed is not None:
                renew_by, paused = renewed
                text = f"✅ 已續期到 {discord.utils.format_dt(renew_by, 'f')}。"
                if paused:
                    text += STILL_PAUSED
            await interaction.response.send_message(text, ephemeral=True)

    return RenewButton
