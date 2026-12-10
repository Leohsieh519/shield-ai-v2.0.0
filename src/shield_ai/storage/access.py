"""存取控制的 repository：`runtime_settings`、`beta_access`、`blacklist`、`users`（02 §3.1、§3.5）。

只負責讀寫；判斷規則與稽核在 `control/access.py`。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import BetaAccess, Blacklist, RuntimeSetting, User


@dataclass(frozen=True, slots=True)
class Block:
    kind: str
    """`user`、`guild` 或 `channel`。"""
    target_id: int
    reason: str | None
    until: datetime | None
    """NULL 是永久封鎖。"""


class AccessRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    # ── runtime_settings ──

    async def runtime(self, keys: list[str]) -> dict[str, Any]:
        """有設定過的 key 才會出現在結果裡。"""
        async with self._sessions() as session:
            rows = await session.scalars(select(RuntimeSetting).where(RuntimeSetting.key.in_(keys)))
            return {row.key: row.value for row in rows}

    async def set_runtime(self, key: str, value: Any, *, actor_id: int, now: datetime) -> Any:
        """回傳舊值（沒設定過是 None）。"""
        async with self._sessions.begin() as session:
            row = await session.get(RuntimeSetting, key)
            old = None if row is None else row.value
            await session.merge(
                RuntimeSetting(key=key, value=value, updated_by=actor_id, updated_at=now)
            )
            return old

    # ── blacklist ──

    async def active_blocks(self, targets: list[tuple[str, int]], now: datetime) -> list[Block]:
        """`targets` 是 `(kind, target_id)`；冷卻已經結束的不算。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Blacklist).where(
                    tuple_(Blacklist.kind, Blacklist.target_id).in_(targets),
                    or_(Blacklist.until.is_(None), Blacklist.until > now),
                )
            )
            return [Block(r.kind, r.target_id, r.reason, r.until) for r in rows]

    async def add_block(
        self,
        kind: str,
        target_id: int,
        *,
        reason: str | None,
        until: datetime | None,
        actor_id: int,
        now: datetime,
    ) -> Block | None:
        """新增或覆蓋；回傳原本的紀錄。"""
        async with self._sessions.begin() as session:
            old = await session.get(Blacklist, (kind, target_id))
            previous = None if old is None else Block(kind, target_id, old.reason, old.until)
            await session.merge(
                Blacklist(
                    kind=kind,
                    target_id=target_id,
                    reason=reason,
                    until=until,
                    added_by=actor_id,
                    added_at=now,
                )
            )
            return previous

    async def remove_block(self, kind: str, target_id: int) -> Block | None:
        """回傳被刪掉的紀錄；本來就沒有時是 None。"""
        async with self._sessions.begin() as session:
            row = await session.get(Blacklist, (kind, target_id))
            if row is None:
                return None
            await session.delete(row)
            return Block(kind, target_id, row.reason, row.until)

    # ── beta_access ──

    async def in_beta(self, user_id: int, guild_id: int | None) -> bool:
        targets = (
            [("user", user_id)] if guild_id is None else [("user", user_id), ("guild", guild_id)]
        )
        async with self._sessions() as session:
            found = await session.scalar(
                select(BetaAccess.kind)
                .where(tuple_(BetaAccess.kind, BetaAccess.target_id).in_(targets))
                .limit(1)
            )
            return found is not None

    async def add_beta(
        self, kind: str, target_id: int, *, note: str | None, actor_id: int, now: datetime
    ) -> bool:
        """已經在名單上時不變，回傳 False。"""
        async with self._sessions.begin() as session:
            if await session.get(BetaAccess, (kind, target_id)) is not None:
                return False
            session.add(
                BetaAccess(
                    kind=kind, target_id=target_id, added_by=actor_id, note=note, added_at=now
                )
            )
            return True

    async def remove_beta(self, kind: str, target_id: int) -> bool:
        """本來就不在名單上時回傳 False。"""
        async with self._sessions.begin() as session:
            row = await session.get(BetaAccess, (kind, target_id))
            if row is None:
                return False
            await session.delete(row)
            return True

    # ── users ──

    async def role(self, user_id: int) -> str | None:
        async with self._sessions() as session:
            return await session.scalar(select(User.role).where(User.user_id == user_id))

    async def set_role(self, user_id: int, role: str, *, now: datetime) -> str | None:
        """回傳舊的角色（沒有資料列是 None）。"""
        async with self._sessions.begin() as session:
            row = await session.get(User, user_id)
            if row is None:
                session.add(User(user_id=user_id, role=role, created_at=now))
                return None
            old, row.role = row.role, role
            return old
