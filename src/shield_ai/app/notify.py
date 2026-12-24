"""`/設定` →「🔔 通知」：長任務完成時怎麼通知、允不允許 bot 私訊（10 §3，#135）。

- 長任務 = 這回合 Agent 用了 `plan`（卡片升級成任務卡，07 §4）。完成時依 `notify_mode`：
  `card` 只更新卡片；`mention` 在頻道 @ 本人；`dm`（預設，#579）私訊本人（不允許私訊時
  改成只更新卡片）。
- 不允許 bot 私訊（`allow_dm = False`）時，D6 的轉私訊也不做：卡片改成提示並停止
  （`InteractionSink`）。
- 提醒與排程（#586）一律私訊；不允許私訊或傳不進去時回報，由 `scheduler` 暫停那個任務。
"""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import discord
import structlog

from shield_ai.adapters.discord.errors import DISCORD_ERRORS, reason
from shield_ai.adapters.discord.renewal import renewal_card
from shield_ai.memory.profile import DEFAULT_NOTIFY, ProfileStore
from shield_ai.scheduler import Delivery

log = structlog.get_logger(__name__)

MENTION, DM = "mention", "dm"

ChannelLookup = Callable[[int], discord.abc.Messageable]
DmLookup = Callable[[int], Awaitable[discord.abc.Messageable]]
"""使用者 id → 和他的私訊頻道（`(await bot.fetch_user(id)).create_dm()`）。"""

DONE = "✅ 你交代的任務完成了"


def _done_text(handle: Any) -> str:
    url = getattr(handle, "jump_url", None)
    return f"{DONE}：{url}" if isinstance(url, str) else f"{DONE}。"


class Notifier:
    def __init__(self, profiles: ProfileStore, channel: ChannelLookup, dm: DmLookup) -> None:
        self._profiles = profiles
        self._channel = channel
        self._dm = dm

    async def allows_dm(self, user_id: int) -> bool:
        return (await self._profiles.get(user_id)).allow_dm is not False

    async def task_done(self, user_id: int, place_id: int, card: Any) -> None:
        """長任務完成：依設定 @ 本人或私訊；失敗只記錄（卡片本身已經更新了）。"""
        profile = await self._profiles.get(user_id)
        mode = profile.notify_mode or DEFAULT_NOTIFY
        try:
            if mode == MENTION:
                await self._channel(place_id).send(
                    f"<@{user_id}> {_done_text(card)}",
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False, roles=False, users=[discord.Object(user_id)]
                    ),
                )
            elif mode == DM and profile.allow_dm is not False:
                await (await self._dm(user_id)).send(_done_text(card))
        except DISCORD_ERRORS as exc:
            log.warning("任務完成通知失敗", mode=mode, status=reason(exc))

    async def remind(self, user_id: int, text: str, planned: datetime | None) -> Delivery:
        """傳提醒；`planned` 是晚了的時候原本的時間。"""
        late = (
            f"\n-# 原本是 {discord.utils.format_dt(planned, 'f')}，晚了一些才送到。"
            if planned
            else ""
        )
        return await self.notice(user_id, f"⏰ {text}{late}")

    async def notice(self, user_id: int, text: str) -> Delivery:
        sent = await self.dm(user_id, content=text)
        return sent if isinstance(sent, Delivery) else Delivery.SENT

    async def ask_renewal(
        self, user_id: int, task_id: int, prompt: str, renew_by: datetime
    ) -> Delivery:
        """問排程要不要續期（#586）。"""
        sent = await self.dm(user_id, view=renewal_card(task_id, prompt, renew_by))
        return sent if isinstance(sent, Delivery) else Delivery.SENT

    async def dm(self, user_id: int, **message: Any) -> discord.Message | Delivery:
        """私訊本人，不會通知訊息裡提到的人；傳不了時回傳原因。"""
        if not await self.allows_dm(user_id):
            return Delivery.REFUSED
        try:
            return await (await self._dm(user_id)).send(
                **message, allowed_mentions=discord.AllowedMentions.none()
            )
        except (discord.Forbidden, discord.NotFound):
            return Delivery.REFUSED
        except DISCORD_ERRORS as exc:
            log.warning("私訊傳送失敗", status=reason(exc))
            return Delivery.FAILED
