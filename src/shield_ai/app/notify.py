"""`/設定` →「🔔 通知」：長任務完成時怎麼通知、允不允許 bot 私訊（10 §3，#135）。

- 長任務 = 這回合 Agent 用了 `plan`（卡片升級成任務卡，07 §4）。完成時依 `notify_mode`：
  `card` 只更新卡片；`mention` 在頻道 @ 本人；`dm`（預設，#579）私訊本人（不允許私訊時
  改成只更新卡片）。
- 不允許 bot 私訊（`allow_dm = False`）時，D6 的轉私訊也不做：卡片改成提示並停止
  （`InteractionSink`）。
- 主動通知的類型與時段是 P4。
"""

from collections.abc import Awaitable, Callable
from typing import Any

import discord
import structlog

from shield_ai.adapters.discord.errors import DISCORD_ERRORS, reason
from shield_ai.memory.profile import DEFAULT_NOTIFY, ProfileStore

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
