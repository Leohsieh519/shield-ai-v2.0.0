"""`moderation_events` 的 repository（02 §4.4、#138）。

原文片段用 `MASTER_KEY` 加密（`storage.types.seal`），清空片段不刪事件：
審查紀錄是防濫用的安全紀錄，刪掉等於累犯歸零（#138 的決定）。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import ModerationEvent
from shield_ai.storage.types import seal


@dataclass(frozen=True, slots=True)
class NewModerationEvent:
    user_id: int
    guild_id: int | None
    channel_id: int
    session_id: str | None
    target: str
    verdict: str
    categories: list[str]
    provider: str
    content_hash: str
    excerpt: str | None
    """原文片段（明文）；寫入時加密。"""
    status: str
    created_at: datetime


class ModerationRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], *, master_key: bytes) -> None:
        self._sessions = sessions
        self._key = master_key

    async def add(self, event: NewModerationEvent) -> int:
        excerpt = None if event.excerpt is None else seal(self._key, event.excerpt)
        row = ModerationEvent(
            user_id=event.user_id,
            guild_id=event.guild_id,
            channel_id=event.channel_id,
            session_id=event.session_id,
            target=event.target,
            verdict=event.verdict,
            categories=event.categories,
            provider=event.provider,
            content_hash=event.content_hash,
            excerpt=excerpt,
            status=event.status,
            created_at=event.created_at,
        )
        async with self._sessions.begin() as session:
            session.add(row)
        return row.id

    async def clear_excerpts(self, *, before: datetime) -> int:
        """清空 `before` 之前建立的事件的原文片段（每日清理工作）。回傳清了幾筆。"""
        return await self._clear(ModerationEvent.created_at < before)

    async def forget_user(self, user_id: int) -> int:
        """「刪除我的所有資料」（#135 呼叫）：只清這個人的原文片段，事件與黑名單保留。"""
        return await self._clear(ModerationEvent.user_id == user_id)

    async def export_user(self, user_id: int) -> list[dict[str, Any]]:
        """「匯出我的所有資料」（#135 呼叫）：只有中繼資料，不含片段、雜湊、處理者。"""
        async with self._sessions() as session:
            rows = await session.execute(
                select(
                    ModerationEvent.created_at,
                    ModerationEvent.target,
                    ModerationEvent.categories,
                    ModerationEvent.status,
                )
                .where(ModerationEvent.user_id == user_id)
                .order_by(ModerationEvent.id)
            )
        return [
            {"created_at": at.isoformat(), "target": target, "categories": cats, "status": status}
            for at, target, cats, status in rows
        ]

    async def _clear(self, condition: Any) -> int:
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(ModerationEvent)
                .where(condition, ModerationEvent.excerpt.is_not(None))
                .values(excerpt=None)
            )
        return int(result.rowcount)  # type: ignore[attr-defined]
