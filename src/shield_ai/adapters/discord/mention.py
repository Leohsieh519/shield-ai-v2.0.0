"""`@bot 內容`：@回覆頻道與 D17 提示（docs/11-user-flows.md §1.4，#133）。

- 伺服器管理員在 `/伺服器設定` 開放的頻道裡，`@Shield AI 內容` 等同於 `&問 內容`。
- 沒開放的頻道：顯示固定文字的提示（D17），不呼叫模型；30 秒後自動刪除；
  同一位使用者在同一個頻道 24 小時內只提示一次；bot 不能發言的頻道不提示。
  提示附「📨 直接用 &問 送出」：只有本人能按，按了才當成 `&問` 處理。
- 只有訊息內容裡**明確** @bot、而且還有其他文字才算；回覆時附帶的自動提及不在內容裡，不算。
- 24 小時的頻率限制放在記憶體：bot 是單一程序，重啟後重算（最多多提示一次）。
"""

import contextlib
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
import structlog
from discord import ui

from shield_ai.adapters.discord.errors import DISCORD_ERRORS, reason
from shield_ai.adapters.discord.interaction_sink import may_send
from shield_ai.adapters.discord.ui import ids, theme

log = structlog.get_logger(__name__)

SEND = "mention_ask"
"""提示上「📨 直接送出」按鈕的動作：session 欄位放使用者，參數放原訊息 id。"""
SEND_LABEL = "直接用 &問 送出這則"
SEND_EMOJI = "📨"
HINT_SECONDS = 30
HINT_EVERY = timedelta(hours=24)
HINT = "-# 💡 這個頻道沒有開啟 @ 回覆。請用 `{prefix}問 你的問題` 或 `/問`。"
ADMIN_LINE = "-# 管理員可以用 `/伺服器設定` 的「@回覆頻道」頁開啟。"
NOT_OWNER = "只有發問的本人可以送出。"
GONE = "找不到原本的訊息，可能已經被刪除了。"

AskMessage = Callable[[discord.Message, str], Awaitable[None]]
"""`(原訊息, 去掉 @bot 的內容)` → 當成 `&問` 處理。"""


def mention_text(content: str, bot_id: int) -> str | None:
    """內容裡明確 @bot 而且還有其他文字時，回傳去掉 @bot 的內容；否則 `None`。"""
    pattern = re.compile(rf"<@!?{bot_id}>")
    if not pattern.search(content):
        return None
    rest = pattern.sub("", content).strip()
    return rest or None


class HintLimiter:
    """同一位使用者在同一個頻道 24 小時內只提示一次（D17）。"""

    def __init__(self, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._clock = clock
        self._last: dict[tuple[int, int], datetime] = {}

    def allow(self, user_id: int, channel_id: int) -> bool:
        now = self._clock()
        # 順便清掉過期的，避免字典一直長大
        self._last = {k: t for k, t in self._last.items() if now - t < HINT_EVERY}
        if (user_id, channel_id) in self._last:
            return False
        self._last[(user_id, channel_id)] = now
        return True


def send_custom_id(user_id: int, message_id: int) -> str:
    return ids.encode(SEND, str(user_id), str(message_id))


def hint_view(prefix: str, user_id: int, message_id: int, *, admin: bool) -> ui.LayoutView:
    text = HINT.format(prefix=f"{prefix} " if prefix[-1].isalnum() else prefix)
    if admin:
        text += "\n" + ADMIN_LINE
    button = ui.Button[ui.LayoutView](
        label=SEND_LABEL, emoji=SEND_EMOJI, custom_id=send_custom_id(user_id, message_id)
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(ui.TextDisplay(text), ui.ActionRow(button)))
    return view


async def send_hint(message: discord.Message, prefix: str, limiter: HintLimiter) -> None:
    """在沒開放 @ 回覆的頻道顯示 D17 提示（不呼叫模型）。"""
    guild = message.guild
    if guild is None or not isinstance(message.author, discord.Member):
        return
    channel = message.channel
    if not isinstance(channel, discord.abc.GuildChannel | discord.Thread):
        return
    if not may_send(channel, channel.permissions_for(guild.me)):
        return
    if not limiter.allow(message.author.id, channel.id):
        return
    view = hint_view(
        prefix,
        message.author.id,
        message.id,
        admin=message.author.guild_permissions.manage_guild,
    )
    try:
        await message.reply(view=view, delete_after=HINT_SECONDS, mention_author=False)
    except DISCORD_ERRORS as exc:
        log.warning("D17 提示送出失敗", status=reason(exc), channel_id=channel.id)


_SEND_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(SEND))


def make_send_button(
    ask: AskMessage, bot_id: Callable[[], int | None]
) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class SendButton(ui.DynamicItem[ui.Button[Any]], template=_SEND_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Button(label=SEND_LABEL, emoji=SEND_EMOJI, custom_id=custom_id))
            parsed = ids.decode(custom_id)
            # template 已保證格式正確
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "SendButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            if interaction.user.id != int(self.parsed.session_id):
                await interaction.response.send_message(NOT_OWNER, ephemeral=True)
                return
            channel = interaction.channel
            me = bot_id()
            if not isinstance(channel, discord.abc.Messageable) or me is None:
                return
            try:
                original = await channel.fetch_message(int(self.parsed.param))
            except (discord.NotFound, discord.Forbidden):
                await interaction.response.send_message(GONE, ephemeral=True)
                return
            text = mention_text(original.content, me)
            if text is None:
                await interaction.response.send_message(GONE, ephemeral=True)
                return
            # 提示的任務完成了：收掉提示，回答卡回覆原訊息
            await interaction.response.defer()
            if interaction.message is not None:
                # 30 秒到了已經自己刪掉
                with contextlib.suppress(discord.NotFound):
                    await interaction.message.delete()
            await ask(original, text)

    return SendButton
