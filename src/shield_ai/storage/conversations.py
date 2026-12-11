"""對話資料表的 repository（01 §10：只有 `storage/` 碰 SQL）。

規則（閒置多久算結束、歷史帶多少）在 `memory/session.py`，這裡只負責讀寫。
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import Conversation, ConversationMessage


@dataclass(frozen=True, slots=True)
class ActiveConversation:
    id: int
    last_active_at: datetime


@dataclass(frozen=True, slots=True)
class StoredMessage:
    role: str
    content: str
    reasoning: str | None


class ConversationRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def active(self, user_id: int, place_id: int) -> ActiveConversation | None:
        """進行中（`ended_at` 是 NULL）的對話；同時有多段時取最新的。"""
        stmt = (
            select(Conversation.id, Conversation.last_active_at)
            .where(
                Conversation.user_id == user_id,
                Conversation.place_id == place_id,
                Conversation.ended_at.is_(None),
            )
            .order_by(Conversation.id.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            row = (await session.execute(stmt)).first()
        return None if row is None else ActiveConversation(row.id, row.last_active_at)

    async def any_for_user(self, user_id: int) -> bool:
        """這位使用者在任何地方有沒有過對話（第一次使用的引導，11 §3.1）。"""
        stmt = select(Conversation.id).where(Conversation.user_id == user_id).limit(1)
        async with self._sessions() as session:
            return (await session.execute(stmt)).first() is not None

    async def end_active(self, user_id: int, place_id: int, now: datetime) -> None:
        stmt = (
            update(Conversation)
            .where(
                Conversation.user_id == user_id,
                Conversation.place_id == place_id,
                Conversation.ended_at.is_(None),
            )
            .values(ended_at=now)
        )
        async with self._sessions.begin() as session:
            await session.execute(stmt)

    async def recent_messages(self, conversation_id: int, limit: int) -> list[StoredMessage]:
        """最近 `limit` 則訊息，由舊到新。"""
        stmt = (
            select(ConversationMessage)
            .where(ConversationMessage.conversation_id == conversation_id)
            .order_by(ConversationMessage.id.desc())
            .limit(limit)
        )
        async with self._sessions() as session:
            rows = (await session.scalars(stmt)).all()
        return [StoredMessage(r.role, r.content, r.reasoning) for r in reversed(rows)]

    async def add_turn(
        self,
        conversation_id: int | None,
        *,
        user_id: int,
        place_id: int,
        guild_id: int | None,
        question: str,
        answer: str,
        reasoning: str | None,
        now: datetime,
    ) -> int:
        """保存一輪問答；`conversation_id` 是 None 時先建立新對話。回傳對話 id。"""
        async with self._sessions.begin() as session:
            if conversation_id is None:
                conversation = Conversation(
                    user_id=user_id,
                    place_id=place_id,
                    guild_id=guild_id,
                    created_at=now,
                    last_active_at=now,
                )
                session.add(conversation)
                await session.flush()
                conversation_id = conversation.id
            else:
                await session.execute(
                    update(Conversation)
                    .where(Conversation.id == conversation_id)
                    .values(last_active_at=now)
                )
            session.add_all(
                [
                    ConversationMessage(
                        conversation_id=conversation_id,
                        role="user",
                        content=question,
                        created_at=now,
                    ),
                    ConversationMessage(
                        conversation_id=conversation_id,
                        role="assistant",
                        content=answer,
                        reasoning=reasoning,
                        created_at=now,
                    ),
                ]
            )
        return conversation_id
