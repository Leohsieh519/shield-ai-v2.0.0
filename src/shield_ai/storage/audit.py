"""`audit_log` 的 repository：`control.audit.Audit` 的 DB 實作（02 §2）。

其他 repo 的寫入要和稽核一起成功、一起失敗時，在同一個 session 裡呼叫 `add_audit`。
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import AuditLog


@dataclass(frozen=True, slots=True)
class Change:
    """誰、做了什麼、對象、原因；舊值與新值由寫入的 repo 填入。"""

    actor_id: int
    action: str
    target: str
    reason: str | None


def add_audit(session: AsyncSession, change: Change, old: Any, new: Any, at: datetime) -> None:
    """在呼叫端的交易裡加一筆 `audit_log`：交易 rollback 時稽核也一起取消。"""
    session.add(
        AuditLog(
            actor_id=change.actor_id,
            action=change.action,
            target=change.target,
            old=old,
            new=new,
            reason=change.reason,
            at=at,
        )
    )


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
            add_audit(session, Change(actor_id, action, target, reason), old, new, self._clock())

    async def recent(self, limit: int) -> list[AuditLog]:
        """最新的在前（`/admin` 查詢與測試用）。"""
        async with self._sessions() as session:
            rows = await session.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit))
            return list(rows)
