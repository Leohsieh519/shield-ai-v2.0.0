"""`sessions` 資料表的 repository：等待回答的 Session（07 §6.1）。

`state` 的內容由 Agent 決定，這裡只原樣存取。
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import AgentSession

WAITING = "waiting"


@dataclass(frozen=True, slots=True)
class WaitingSession:
    user_id: int
    state: str
    expires_at: datetime


class SessionRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def save_waiting(
        self,
        session_id: str,
        *,
        user_id: int,
        guild_id: int | None,
        place_id: int,
        state: str,
        now: datetime,
        expires_at: datetime,
    ) -> None:
        """同時刪掉已經過期的等待紀錄：沒人回答的提問不會永遠留在 DB（每列都含完整 messages）。"""
        async with self._sessions.begin() as session:
            await session.execute(delete(AgentSession).where(AgentSession.expires_at < now))
            await session.merge(
                AgentSession(
                    id=session_id,
                    user_id=user_id,
                    guild_id=guild_id,
                    place_id=place_id,
                    status=WAITING,
                    state=state,
                    created_at=now,
                    expires_at=expires_at,
                )
            )

    async def peek_waiting(self, session_id: str) -> WaitingSession | None:
        """只讀不刪（UI 顯示題目用）。"""
        async with self._sessions() as session:
            row = await session.scalar(
                select(AgentSession).where(
                    AgentSession.id == session_id, AgentSession.status == WAITING
                )
            )
        return None if row is None else WaitingSession(row.user_id, row.state, row.expires_at)

    async def take_waiting(self, session_id: str) -> WaitingSession | None:
        """取出並刪除：同一個提問只能回答一次（例如兩個人同時按、或重複點擊）。"""
        async with self._sessions.begin() as session:
            row = await session.scalar(
                select(AgentSession).where(
                    AgentSession.id == session_id, AgentSession.status == WAITING
                )
            )
            if row is None:
                return None
            await session.delete(row)
            return WaitingSession(row.user_id, row.state, row.expires_at)

    async def delete(self, session_id: str) -> None:
        async with self._sessions.begin() as session:
            await session.execute(delete(AgentSession).where(AgentSession.id == session_id))
