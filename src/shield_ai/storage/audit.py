"""`audit_log` 的 repository：`control.audit.Audit` 的 DB 實作（02 §2）。"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import AuditLog


class AuditRepo:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._clock = clock

    async def record(
        self,
        actor_id: int,
        action: str,
        target: str,
        old: Any,
        new: Any,
        reason: str | None,
    ) -> None:
        async with self._sessions.begin() as session:
            session.add(
                AuditLog(
                    actor_id=actor_id,
                    action=action,
                    target=target,
                    old=old,
                    new=new,
                    reason=reason,
                    at=self._clock(),
                )
            )

    async def recent(self, limit: int) -> list[AuditLog]:
        """最新的在前（`/admin` 查詢與測試用）。"""
        async with self._sessions() as session:
            rows = await session.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit))
            return list(rows)
