"""`guild_settings` 的 repository：`/伺服器設定` 的前綴、@回覆頻道、@ 提示開關（11 §1.1、§1.4）
與核准者（02 §3.3、#279）。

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
    approver: str = "self"
    """誰能按核准卡：`self`（觸發者本人）、`role`（有 `approver_role_id` 的人）、`developer`。"""
    approver_role_id: int | None = None
    persona: tuple[str, str] | None = None
    """伺服器人設的（名字, 內容）；None = 用平常的方式說話（#734）。"""


class GuildSettingsRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def get(self, guild_id: int) -> GuildConfig:
        async with self._sessions() as session:
            row = await session.get(GuildSettings, guild_id)
            if row is None:
                return GuildConfig()
            return GuildConfig(
                tuple(row.prefixes),
                tuple(row.reply_channels),
                row.mention_hint,
                row.approver,
                row.approver_role_id,
                (row.persona_name, row.persona) if row.persona_name and row.persona else None,
            )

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

    async def set_approver(
        self, guild_id: int, approver: str, role_id: int | None, *, change: Change, now: datetime
    ) -> None:
        """核准者和角色一起寫、一筆稽核；`role` 以外不留角色。"""
        role_id = role_id if approver == "role" else None
        new = {"approver": approver, "role_id": role_id}
        async with self._sessions.begin() as session:
            row = await session.get(GuildSettings, guild_id)
            old = (
                {"approver": "self", "role_id": None}
                if row is None
                else {"approver": row.approver, "role_id": row.approver_role_id}
            )
            if old == new:
                return
            if row is None:
                row = GuildSettings(guild_id=guild_id, prefixes=[], reply_channels=[])
                session.add(row)
            row.approver, row.approver_role_id = approver, role_id
            row.updated_by = change.actor_id
            row.updated_at = now
            add_audit(session, change, old, new, now)

    async def set_persona(
        self, guild_id: int, persona: tuple[str, str] | None, *, change: Change, now: datetime
    ) -> None:
        """名字與內容一起寫；None = 清掉。稽核只記有沒有設定與長度，不記內容。"""
        async with self._sessions.begin() as session:
            row = await session.get(GuildSettings, guild_id)
            if row is None:
                row = GuildSettings(guild_id=guild_id, prefixes=[], reply_channels=[])
                session.add(row)
            old = None if row.persona is None else {"chars": len(row.persona)}
            row.persona_name, row.persona = persona or (None, None)
            row.updated_by = change.actor_id
            row.updated_at = now
            new = None if persona is None else {"chars": len(persona[1])}
            add_audit(session, change, old, new, now)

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
