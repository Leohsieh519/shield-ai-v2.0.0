"""存取控制的 repository：`runtime_settings`、`beta_access`、`blacklist`、`users`（02 §3.1、§3.5）。

只負責讀寫；判斷規則在 `control/access.py`。每一個寫入都在同一個交易裡寫稽核（`add_audit`），
一起成功、一起失敗（02 §2）；沒有實際變更時不寫。
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import BetaAccess, Blacklist, RuntimeSetting, User


@dataclass(frozen=True, slots=True)
class Block:
    kind: str
    """`user`、`guild` 或 `channel`。"""
    target_id: int
    reason: str | None
    until: datetime | None
    """NULL 是永久封鎖。"""

    def as_json(self) -> dict[str, Any]:
        """稽核日誌的舊值 / 新值。"""
        return {
            "reason": self.reason,
            "until": None if self.until is None else self.until.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class Beta:
    kind: str
    """`user` 或 `guild`。"""
    target_id: int
    note: str | None


class AccessRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    # ── runtime_settings ──

    async def runtime(self, keys: list[str]) -> dict[str, Any]:
        """有設定過的 key 才會出現在結果裡。"""
        async with self._sessions() as session:
            rows = await session.scalars(select(RuntimeSetting).where(RuntimeSetting.key.in_(keys)))
            return {row.key: row.value for row in rows}

    async def set_runtime(
        self,
        key: str,
        value: Any,
        *,
        change: Change,
        now: datetime,
        only_if: Callable[[Any], bool] | None = None,
    ) -> bool:
        """`only_if` 用目前的值判斷還要不要寫；不寫時回傳 False，也不寫稽核。"""
        async with self._sessions.begin() as session:
            # SQLite 驅動到第一次寫入才開始交易；先做一次不改內容的 UPDATE 取得寫入鎖，
            # 下面讀到的才是最新的值，兩個同時的操作不會都以為自己是第一個
            await session.execute(
                update(RuntimeSetting).where(RuntimeSetting.key == key).values(key=key)
            )
            row = await session.get(RuntimeSetting, key)
            old = None if row is None else row.value
            if only_if is not None and not only_if(old):
                return False
            await session.merge(
                RuntimeSetting(key=key, value=value, updated_by=change.actor_id, updated_at=now)
            )
            add_audit(session, change, old, value, now)
        return True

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

    async def blocks(self, now: datetime) -> list[Block]:
        """目前有效的黑名單（`/admin` 存取頁顯示用）：永久的在前，冷卻的依到期時間排序。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Blacklist)
                .where(or_(Blacklist.until.is_(None), Blacklist.until > now))
                .order_by(
                    Blacklist.until.is_not(None),
                    Blacklist.until,
                    Blacklist.added_at.desc(),
                    Blacklist.kind,
                    Blacklist.target_id,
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
        change: Change,
        now: datetime,
    ) -> None:
        """新增或覆蓋。"""
        async with self._sessions.begin() as session:
            row = await session.get(Blacklist, (kind, target_id))
            old = None if row is None else Block(kind, target_id, row.reason, row.until).as_json()
            await session.merge(
                Blacklist(
                    kind=kind,
                    target_id=target_id,
                    reason=reason,
                    until=until,
                    added_by=change.actor_id,
                    added_at=now,
                )
            )
            new = Block(kind, target_id, reason, until).as_json()
            add_audit(session, change, old, new, now)

    async def remove_block(
        self, kind: str, target_id: int, *, change: Change, now: datetime
    ) -> None:
        async with self._sessions.begin() as session:
            row = await session.get(Blacklist, (kind, target_id))
            if row is None:
                return
            await session.delete(row)
            old = Block(kind, target_id, row.reason, row.until).as_json()
            add_audit(session, change, old, None, now)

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

    async def beta_list(self) -> list[Beta]:
        """內測名單（`/admin` 存取頁顯示用）：依類型分組，同類型新加的在前。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(BetaAccess).order_by(
                    BetaAccess.kind, BetaAccess.added_at.desc(), BetaAccess.target_id
                )
            )
            return [Beta(r.kind, r.target_id, r.note) for r in rows]

    async def add_beta(self, kind: str, target_id: int, *, change: Change, now: datetime) -> None:
        """已經在名單上時不變。`change.reason` 同時存成名單的 `note`。"""
        async with self._sessions.begin() as session:
            if await session.get(BetaAccess, (kind, target_id)) is not None:
                return
            session.add(
                BetaAccess(
                    kind=kind,
                    target_id=target_id,
                    added_by=change.actor_id,
                    note=change.reason,
                    added_at=now,
                )
            )
            add_audit(session, change, None, True, now)

    async def remove_beta(
        self, kind: str, target_id: int, *, change: Change, now: datetime
    ) -> None:
        async with self._sessions.begin() as session:
            row = await session.get(BetaAccess, (kind, target_id))
            if row is None:
                return
            await session.delete(row)
            add_audit(session, change, True, None, now)

    # ── users ──

    async def role(self, user_id: int) -> str | None:
        async with self._sessions() as session:
            return await session.scalar(select(User.role).where(User.user_id == user_id))

    async def developers(self) -> list[int]:
        async with self._sessions() as session:
            rows = await session.scalars(
                select(User.user_id).where(User.role == "developer").order_by(User.user_id)
            )
            return list(rows)

    async def set_role(self, user_id: int, role: str, *, change: Change, now: datetime) -> None:
        async with self._sessions.begin() as session:
            row = await session.get(User, user_id)
            old = None if row is None else row.role
            if row is None:
                session.add(User(user_id=user_id, role=role, created_at=now))
            else:
                row.role = role
            add_audit(session, change, old, role, now)
