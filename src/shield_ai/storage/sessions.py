"""`sessions` 資料表的 repository：進行中的 Session（07 §4.2、§6.1，#255）。

- `running`：執行中，每一步結束時存一次；回合結束就刪掉。
- `waiting_answer`：等待回答 `ask_user`。
- `waiting_approval`：等待使用者核准 `DANGEROUS` 工具（#269）。
- `paused`：bot 重啟時還在執行中的，等使用者按「▶ 繼續」。

`state` 的內容由 Agent 決定，這裡只原樣存取。
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import AgentSession

RUNNING = "running"
WAITING = "waiting_answer"
APPROVAL = "waiting_approval"
PAUSED = "paused"


@dataclass(frozen=True, slots=True)
class StoredSession:
    user_id: int
    state: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class PausedSession:
    """bot 重啟時改成暫停的 Session；有卡片位置時，UI 把卡片改成暫停。"""

    session_id: str
    user_id: int
    state: str
    card_channel_id: int | None
    card_message_id: int | None


@dataclass(frozen=True, slots=True)
class TaskRecord:
    """`/任務` 清單的一列（#290）：某位使用者還沒結束的 Session。"""

    session_id: str
    user_id: int
    guild_id: int | None
    status: str
    state: str
    card_channel_id: int | None
    card_message_id: int | None
    created_at: datetime


def _record(row: AgentSession) -> TaskRecord:
    return TaskRecord(
        row.id,
        row.user_id,
        row.guild_id,
        row.status,
        row.state,
        row.card_channel_id,
        row.card_message_id,
        row.created_at,
    )


class SessionRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def save(
        self,
        session_id: str,
        *,
        status: str,
        user_id: int,
        guild_id: int | None,
        place_id: int,
        state: str,
        now: datetime,
        expires_at: datetime,
    ) -> None:
        """同時刪掉已經過期的紀錄：沒人回答、沒人繼續的 Session 不會永遠留在 DB
        （每列都含完整 messages）。已經存在時只更新狀態，卡片位置不動。"""
        values = {
            "id": session_id,
            "user_id": user_id,
            "guild_id": guild_id,
            "place_id": place_id,
            "status": status,
            "state": state,
            "created_at": now,
            "updated_at": now,
            "expires_at": expires_at,
        }
        stmt = insert(AgentSession).values(values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[AgentSession.id],
            set_={k: stmt.excluded[k] for k in ("status", "state", "updated_at", "expires_at")},
        )
        async with self._sessions.begin() as session:
            await session.execute(delete(AgentSession).where(AgentSession.expires_at < now))
            await session.execute(stmt)

    async def _peek(self, session_id: str, status: str) -> StoredSession | None:
        async with self._sessions() as session:
            row = await session.scalar(
                select(AgentSession).where(
                    AgentSession.id == session_id, AgentSession.status == status
                )
            )
        return None if row is None else StoredSession(row.user_id, row.state, row.expires_at)

    async def _take(self, session_id: str, status: str) -> StoredSession | None:
        """取出並刪除：同一個 Session 只能接續一次（例如兩個人同時按、或重複點擊）。"""
        async with self._sessions.begin() as session:
            row = await session.scalar(
                select(AgentSession).where(
                    AgentSession.id == session_id, AgentSession.status == status
                )
            )
            if row is None:
                return None
            await session.delete(row)
            return StoredSession(row.user_id, row.state, row.expires_at)

    async def peek_waiting(self, session_id: str) -> StoredSession | None:
        """只讀不刪（UI 顯示題目用）。"""
        return await self._peek(session_id, WAITING)

    async def take_waiting(self, session_id: str) -> StoredSession | None:
        return await self._take(session_id, WAITING)

    async def peek_approval(self, session_id: str) -> StoredSession | None:
        """等待核准的 Session（UI 確認按的人是不是提問者本人）。"""
        return await self._peek(session_id, APPROVAL)

    async def take_approval(self, session_id: str) -> StoredSession | None:
        return await self._take(session_id, APPROVAL)

    async def peek_running(self, session_id: str) -> StoredSession | None:
        """執行中的 Session（任務卡的暫停、補充指示要確認是不是提問者本人）。"""
        return await self._peek(session_id, RUNNING)

    async def peek_paused(self, session_id: str) -> StoredSession | None:
        return await self._peek(session_id, PAUSED)

    async def take_paused(self, session_id: str) -> StoredSession | None:
        return await self._take(session_id, PAUSED)

    async def list_user(self, user_id: int, now: datetime) -> list[TaskRecord]:
        """這位使用者還沒結束、沒過期的 Session，新的在前（`/任務`，#290）。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(AgentSession)
                .where(AgentSession.user_id == user_id, AgentSession.expires_at >= now)
                .order_by(AgentSession.created_at.desc(), AgentSession.id)
            )
            return [_record(row) for row in rows]

    async def find(self, session_id: str, now: datetime) -> TaskRecord | None:
        """不論狀態讀一筆沒過期的 Session（`/任務` 的停止要重新確認狀態與本人）。"""
        async with self._sessions() as session:
            row = await session.scalar(
                select(AgentSession).where(
                    AgentSession.id == session_id, AgentSession.expires_at >= now
                )
            )
        return None if row is None else _record(row)

    async def set_card(self, session_id: str, channel_id: int, message_id: int) -> None:
        """卡片送出後記下位置；Session 已經結束（沒有這筆）時什麼都不做。"""
        async with self._sessions.begin() as session:
            await session.execute(
                update(AgentSession)
                .where(AgentSession.id == session_id)
                .values(card_channel_id=channel_id, card_message_id=message_id)
            )

    async def pause_running(self, now: datetime, expires_at: datetime) -> list[PausedSession]:
        """bot 啟動時：上次還在執行中的全部改成暫停（不自動重跑，#253 第 2 點）。"""
        async with self._sessions.begin() as session:
            rows = list(
                await session.scalars(select(AgentSession).where(AgentSession.status == RUNNING))
            )
            await session.execute(
                update(AgentSession)
                .where(AgentSession.status == RUNNING)
                .values(status=PAUSED, updated_at=now, expires_at=expires_at)
            )
            return [
                PausedSession(r.id, r.user_id, r.state, r.card_channel_id, r.card_message_id)
                for r in rows
            ]

    async def delete_running(self, session_id: str) -> None:
        """回合結束：刪掉執行中的紀錄。停在等待回答、等待核准的不動。"""
        async with self._sessions.begin() as session:
            await session.execute(
                delete(AgentSession).where(
                    AgentSession.id == session_id, AgentSession.status == RUNNING
                )
            )

    async def delete(self, session_id: str) -> None:
        async with self._sessions.begin() as session:
            await session.execute(delete(AgentSession).where(AgentSession.id == session_id))
