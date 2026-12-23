"""`reset_cards`、`usage_resets` 的 repository（05 §4 重置、#318）。

重置只記下時間，不動 `usage_events`：費用與預算統計不受影響（`UsageRepo.counted_from`）。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import ResetCard, UsageReset
from shield_ai.storage.usage import last_reset, points_used


@dataclass(frozen=True, slots=True)
class Card:
    id: int
    expires_at: datetime | None
    """None 是不會過期。"""


class ResetRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def reset(self, user_id: int | None, *, change: Change, now: datetime) -> None:
        """立即重置；`user_id` 是 None 時重置所有人。"""
        async with self._sessions.begin() as session:
            session.add(UsageReset(user_id=user_id, created_by=change.actor_id, created_at=now))
            add_audit(session, change, None, None, now)

    async def give(
        self,
        user_id: int,
        count: int,
        expires_at: datetime | None,
        *,
        change: Change,
        now: datetime,
    ) -> None:
        async with self._sessions.begin() as session:
            session.add_all(
                ResetCard(
                    user_id=user_id,
                    created_by=change.actor_id,
                    created_at=now,
                    expires_at=expires_at,
                )
                for _ in range(count)
            )
            new = {"count": count, "expires_at": expires_at and expires_at.isoformat()}
            add_audit(session, change, None, new, now)

    async def cards(self, user_id: int, now: datetime) -> Sequence[Card]:
        """還能用的卡，快到期的在前。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(ResetCard)
                .where(
                    ResetCard.user_id == user_id,
                    ResetCard.used_at.is_(None),
                    or_(ResetCard.expires_at.is_(None), ResetCard.expires_at > now),
                )
                .order_by(ResetCard.expires_at.is_(None), ResetCard.expires_at, ResetCard.id)
            )
            return [Card(r.id, r.expires_at) for r in rows]

    async def use(
        self, user_id: int, card_id: int, start: datetime, now: datetime
    ) -> Literal["used", "gone", "nothing_to_reset"]:
        """用掉這一張並重置；`start` 是目前的點數從什麼時候開始算。

        先更新卡片取得寫入鎖，再檢查有沒有扣過點數：同時按很多次、或同時用不同的卡，
        第二次都會看到已經重置過，不會多用一張。
        """
        async with self._sessions.begin() as session:
            taken = await session.scalar(
                update(ResetCard)
                .where(
                    ResetCard.id == card_id,
                    ResetCard.user_id == user_id,
                    ResetCard.used_at.is_(None),
                    or_(ResetCard.expires_at.is_(None), ResetCard.expires_at > now),
                )
                .values(used_at=now)
                .returning(ResetCard.id)
            )
            if taken is None:
                return "gone"
            last = await session.scalar(last_reset(user_id))
            since = start if last is None else max(start, last)
            if not await session.scalar(points_used(user_id, since)):
                await session.rollback()
                return "nothing_to_reset"
            session.add(UsageReset(user_id=user_id, created_by=user_id, created_at=now))
            return "used"
