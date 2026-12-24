"""有新的待審內容時私訊創造者（`CREATOR_ID`），在私訊上直接處理（02 §4.4、#598）。

- 只通知創造者一個人，不通知其他 Developer（Leo 2026-12-24 決定）。
- 卡片一次放一筆事件；處理完換成下一筆，都處理完就說明。`WINDOW` 內又有新的事件時，
  改同一則訊息的筆數，不另外傳。
- 原文按了才解密並寫稽核，不寫在通知裡：私訊會一直留著，超過片段的保存期限。
- 按鈕 `sa:1:mod:{事件編號}:{動作}`：每次都重查是不是創造者與 Developer，bot 重啟後照樣能按。
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import discord
import structlog
from discord import ui

from shield_ai.adapters.discord.admin import (
    NEEDS_VIEW,
    RESOLVED_ELSEWHERE,
    TARGET_LABELS,
    Home,
    categories,
    clear_event,
    confirm_event,
    notice,
    place,
    role_of,
    show_excerpt,
    stamp,
)
from shield_ai.adapters.discord.errors import DISCORD_ERRORS, reason
from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.storage.moderation import QueuedEvent

log = structlog.get_logger(__name__)

ACTION = "mod"
VIEW, FALSE_POSITIVE, CONFIRM = "view", "false", "confirm"
WINDOW = timedelta(minutes=10)
DENIED = "⛔ 只有創造者可以在這裡審核。"
ALL_DONE = "✅ 待審的內容都處理完了。"

Send = Callable[[ui.LayoutView], Awaitable[discord.Message | None]]
"""私訊創造者；傳不了時回傳 None（原因由傳送的那一邊記錄）。"""


def alert_card(event: QueuedEvent, total: int, note: str = "") -> ui.LayoutView:
    lines = [
        "### 🛡️ 有內容被審查擋下，等你審核",
        *([note] if note else []),
        f"目前共 **{total}** 筆待處理，這是 `#{event.id}`：",
        f"- 使用者：<@{event.user_id}> `{event.user_id}` · 地方：{place(event)}",
        f"- 時間：{stamp(event)}（台灣時間）",
        f"- 對象：{TARGET_LABELS[event.target]} · 分類：{categories(event)}",
        "-# 原文按了才會顯示。要警告、冷卻或封鎖，請到 /admin 的 🛡️ 審查。",
    ]
    style = discord.ButtonStyle
    row = ui.ActionRow[ui.LayoutView]()
    for action, label, color in (
        (VIEW, "👁 顯示原文", style.secondary),
        (FALSE_POSITIVE, "✅ 誤判", style.success),
        (CONFIRM, "⚠️ 確認", style.danger),
    ):
        custom_id = ids.encode(ACTION, str(event.id), action)
        row.add_item(ui.Button(label=label, style=color, custom_id=custom_id))
    view = ui.LayoutView(timeout=None)
    view.add_item(
        ui.Container(ui.TextDisplay("\n".join(lines)), row, accent_color=theme.ANSWER_COLOR)
    )
    return view


class ModerationAlerts:
    def __init__(self, home: Home, creator_id: int, send: Send) -> None:
        self._home = home
        self._creator_id = creator_id
        self._send = send
        self._lock = asyncio.Lock()
        self._running: set[asyncio.Task[None]] = set()
        self._message: discord.Message | None = None
        """最近一則通知；重啟後不記得，下一筆就另外傳。"""
        self._sent_at: datetime | None = None
        self._shown: int | None = None
        """那則通知現在顯示的事件。"""

    def schedule(self) -> None:
        """有新的待審事件：在背景通知，不讓被擋的人多等。"""
        task = asyncio.create_task(self._notify())
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    async def _notify(self) -> None:
        try:
            async with self._lock:
                await self._update()
        except Exception:
            log.exception("moderation_alert_failed")

    async def _update(self) -> None:
        events, total = await self._home.moderation.events(statuses=("pending",), limit=1)
        if not events:  # 通知送出前就在 /admin 處理掉了
            return
        now = self._home.access.now()
        if self._message is not None and self._sent_at is not None and self._shown is not None:
            shown = await self._home.moderation.get(self._shown)
            if now - self._sent_at < WINDOW and shown is not None and shown.status == "pending":
                try:
                    await self._message.edit(view=alert_card(shown, total))
                    return
                except DISCORD_ERRORS as exc:  # 例如訊息被刪掉了：另外傳一則
                    log.warning("審查通知更新失敗", status=reason(exc))
        message = await self._send(alert_card(events[0], total))
        if message is not None:
            self._message, self._sent_at, self._shown = message, now, events[0].id

    async def press(self, interaction: discord.Interaction, event_id: int, action: str) -> None:
        home = self._home
        if (
            interaction.user.id != self._creator_id
            or await role_of(interaction, home.access) != "developer"
        ):
            await interaction.response.send_message(DENIED, ephemeral=True)
            return
        if action == VIEW:
            await show_excerpt(interaction, home, event_id)
            return
        event = await home.moderation.get(event_id)
        if event is None or event.status != "pending":
            await interaction.response.defer()
            await self._next(interaction, RESOLVED_ELSEWHERE)
            return
        if action == FALSE_POSITIVE:
            if await home.violations.needs_view(event, interaction.user.id):
                await interaction.response.send_message(NEEDS_VIEW, ephemeral=True)
                return
            await interaction.response.defer()  # 要私訊本人，先回應 interaction
            note = await clear_event(interaction, home.violations, event)
        else:
            await interaction.response.defer()
            done = await confirm_event(interaction, home, event)
            note = f"⚠️ 事件 #{event.id} 標為確認。" if done else RESOLVED_ELSEWHERE
        await self._next(interaction, note)

    async def _next(self, interaction: discord.Interaction, note: str) -> None:
        """換成下一筆待處理的事件（新的在前）。"""
        async with self._lock:
            events, total = await self._home.moderation.events(statuses=("pending",), limit=1)
            view = alert_card(events[0], total, note) if events else notice(f"{note}\n{ALL_DONE}")
            await interaction.edit_original_response(view=view)
            pressed, latest = interaction.message, self._message
            if pressed is not None and latest is not None and pressed.id == latest.id:
                self._shown = events[0].id if events else None


_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(ACTION))


def make_alert_button(alerts: ModerationAlerts) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class AlertButton(ui.DynamicItem[ui.Button[Any]], template=_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Button(label="審核", custom_id=custom_id))
            parsed = ids.decode(custom_id)
            assert parsed is not None  # template 已保證格式正確
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "AlertButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            await alerts.press(interaction, int(self.parsed.session_id), self.parsed.param)

    return AlertButton
