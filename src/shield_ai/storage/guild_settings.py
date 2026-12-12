"""`guild_settings` 的 repository：`/伺服器設定` 的前綴、@回覆頻道與 @ 提示開關（11 §1.1、§1.4）。

只負責讀寫；寫入和稽核在同一個交易裡（`add_audit`），沒有實際變更時不寫。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import GuildSettings


@dataclass(frozen=True, slots=True)
class GuildConfig:
    prefixes: tuple[str, ...] = ()
    """這個伺服器可用的全部前綴；空的 = 預設的 `&`（D9）。"""
    reply_channels: tuple[int, ...] = ()
    mention_hint: bool = True
    """沒開放的頻道 @bot 時是否顯示 D17 提示；關掉就不回應。"""


class GuildSettingsRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def get(self, guild_id: int) -> GuildConfig:
        async with self._sessions() as session:
            row = await session.get(GuildSettings, guild_id)
            if row is None:
                return GuildConfig()
            return GuildConfig(tuple(row.prefixes), tuple(row.reply_channels), row.mention_hint)

    async def set_prefixes(
        self, guild_id: int, prefixes: Sequence[str], *, change: Change, now: datetime
    ) -> None:
        await self._set(guild_id, "prefixes", list(prefixes), [], change=change, now=now)

    async def set_reply_channels(
        self, guild_id: int, channel_ids: Sequence[int], *, change: Change, now: datetime
    ) -> None:
        await self._set(guild_id, "reply_channels", list(channel_ids), [], change=change, now=now)

    async def set_mention_hint(
        self, guild_id: int, enabled: bool, *, change: Change, now: datetime
    ) -> None:
        await self._set(guild_id, "mention_hint", enabled, True, change=change, now=now)

    async def _set(
        self,
        guild_id: int,
        field: str,
        value: list[str] | list[int] | bool,
        default: list[str] | list[int] | bool,
        *,
        change: Change,
        now: datetime,
    ) -> None:
        async with self._sessions.begin() as session:
            row = await session.get(GuildSettings, guild_id)
            old = default if row is None else getattr(row, field)
            if old == value:
                return
            if row is None:
                row = GuildSettings(guild_id=guild_id, prefixes=[], reply_channels=[])
                session.add(row)
            setattr(row, field, value)
            row.updated_by = change.actor_id
            row.updated_at = now
            add_audit(session, change, old, value, now)
