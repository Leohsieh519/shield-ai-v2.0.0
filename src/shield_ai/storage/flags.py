"""`flags` 的 repository（02 §2、§3.3）。

只負責讀寫；分層規則在 `control/flags.py`。寫入和稽核在同一個交易裡（`add_audit`），
一起成功、一起失敗（02 §2）；沒有實際變更時不寫。
"""

from datetime import datetime

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import Flag


class FlagRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def values(self, key: str, targets: list[tuple[str, int]]) -> dict[str, bool]:
        """`targets` 是 `(scope, scope_id)`，每個 scope 最多一個；有設定的才會出現在結果裡。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Flag).where(Flag.key == key, tuple_(Flag.scope, Flag.scope_id).in_(targets))
            )
            return {row.scope: row.enabled for row in rows}

    async def set(
        self,
        scope: str,
        scope_id: int,
        key: str,
        enabled: bool | None,
        *,
        change: Change,
        now: datetime,
    ) -> None:
        """`enabled` 是 None 時刪除設定（改回沿用上層）。"""
        async with self._sessions.begin() as session:
            row = await session.get(Flag, (scope, scope_id, key))
            old = None if row is None else row.enabled
            if old == enabled:
                return
            if enabled is None:
                await session.delete(row)
            else:
                await session.merge(
                    Flag(
                        scope=scope,
                        scope_id=scope_id,
                        key=key,
                        enabled=enabled,
                        updated_by=change.actor_id,
                        updated_at=now,
                    )
                )
            add_audit(session, change, old, enabled, now)
