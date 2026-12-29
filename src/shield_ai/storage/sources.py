"""`answer_sources` 的 repository：回答讀過的全部網址，給「🔗 全部來源」按鈕用（#660）。"""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, or_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import AnswerSources


class SourceRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def save(self, session_id: str, user_id: int, urls: Sequence[str], now: datetime) -> None:
        async with self._sessions.begin() as session:
            await session.merge(
                AnswerSources(
                    session_id=session_id, user_id=user_id, urls=list(urls), created_at=now
                )
            )

    async def get(self, session_id: str) -> tuple[str, ...]:
        """沒有存、或已經過期刪掉時是空的。"""
        async with self._sessions() as session:
            row = await session.get(AnswerSources, session_id)
        return tuple(row.urls) if row is not None else ()

    async def purge(self, now: datetime, *, days: int, shorter: Mapping[int, int]) -> int:
        """刪掉超過保留期限的，回傳刪了幾筆；參數和 `ConversationRepo.purge` 相同。"""
        created = AnswerSources.created_at
        expired = or_(
            created < now - timedelta(days=days),
            *(
                and_(AnswerSources.user_id == user_id, created < now - timedelta(days=user_days))
                for user_id, user_days in shorter.items()
            ),
        )
        async with self._sessions.begin() as session:
            result = await session.execute(delete(AnswerSources).where(expired))
        return int(getattr(result, "rowcount", 0) or 0)
