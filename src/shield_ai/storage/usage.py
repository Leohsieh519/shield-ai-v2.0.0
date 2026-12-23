"""`usage_events` 的 repository（01 §10：只有 `storage/` 碰 SQL）。"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Select, distinct, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import UsageEvent, UsageReset


@dataclass(frozen=True, slots=True)
class UsageRecord:
    user_id: int
    guild_id: int | None
    session_id: str
    model: str
    purpose: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    cost_usd: float
    created_at: datetime
    points: int | None = None
    """正式計費扣的點數，單位 0.1 點（05 §4、#318）；一個回合只有一筆有值。"""


def count_turns(user_id: int, since: datetime) -> Select[int]:
    """見 `UsageRepo.turns_since`。"""
    return select(func.count(distinct(UsageEvent.session_id))).where(
        UsageEvent.user_id == user_id,
        UsageEvent.created_at >= since,
        UsageEvent.purpose != "memory",
    )


def last_reset(user_id: int) -> Select[datetime]:
    """這位使用者或所有人最後一次重置的時間。"""
    return select(func.max(UsageReset.created_at)).where(
        or_(UsageReset.user_id == user_id, UsageReset.user_id.is_(None))
    )


class UsageRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def add(self, record: UsageRecord) -> None:
        async with self._sessions.begin() as session:
            session.add(
                UsageEvent(
                    user_id=record.user_id,
                    guild_id=record.guild_id,
                    session_id=record.session_id,
                    model=record.model,
                    purpose=record.purpose,
                    input_tokens=record.input_tokens,
                    output_tokens=record.output_tokens,
                    cached_tokens=record.cached_tokens,
                    reasoning_tokens=record.reasoning_tokens,
                    cost_usd=record.cost_usd,
                    created_at=record.created_at,
                    points=record.points,
                )
            )

    async def turns_since(self, user_id: int, since: datetime) -> int:
        """這位使用者從 `since` 起用了幾個回合（不同的 session_id）。

        背景的記憶工作（`purpose='memory'`）不算：對話摘要用自己的 session_id，
        自動擷取可能過了午夜才跑完，都不是使用者又問了一次。
        """
        async with self._sessions() as session:
            return int((await session.execute(count_turns(user_id, since))).scalar_one())

    async def counted_from(self, user_id: int, day: datetime) -> datetime:
        """今天的點數與回合數從什麼時候開始算：`day`（今天午夜）或之後最後一次重置（#318）。"""
        async with self._sessions() as session:
            last = await session.scalar(last_reset(user_id))
        return day if last is None else max(day, last)

    async def first_use(self, user_id: int) -> datetime | None:
        """這位使用者第一次使用的時間；還沒用過是 None（試用活動判斷新使用者，#318）。"""
        stmt = select(func.min(UsageEvent.created_at)).where(UsageEvent.user_id == user_id)
        async with self._sessions() as session:
            return (await session.execute(stmt)).scalar_one()

    async def points_since(self, user_id: int, since: datetime) -> int:
        """這位使用者從 `since` 起扣了多少點（單位 0.1 點）。"""
        stmt = select(func.coalesce(func.sum(UsageEvent.points), 0)).where(
            UsageEvent.user_id == user_id, UsageEvent.created_at >= since
        )
        async with self._sessions() as session:
            return int((await session.execute(stmt)).scalar_one())

    async def tool_uses_since(
        self, since: datetime, *, user_id: int | None = None, guild_id: int | None = None
    ) -> dict[str, int]:
        """從 `since` 起各工具執行了幾次（`purpose='tool'`）：這位使用者的，或這個伺服器的。"""
        stmt = (
            select(UsageEvent.model, func.count())
            .where(UsageEvent.purpose == "tool", UsageEvent.created_at >= since)
            .group_by(UsageEvent.model)
        )
        if user_id is not None:
            stmt = stmt.where(UsageEvent.user_id == user_id)
        if guild_id is not None:
            stmt = stmt.where(UsageEvent.guild_id == guild_id)
        async with self._sessions() as session:
            return {name: int(n) for name, n in (await session.execute(stmt)).all()}

    async def cost_since(self, since: datetime, *, guild_id: int | None = None) -> float:
        """從 `since` 起的總花費（USD）：全域，或只算 `guild_id` 這個伺服器的。"""
        stmt = select(func.coalesce(func.sum(UsageEvent.cost_usd), 0.0)).where(
            UsageEvent.created_at >= since
        )
        if guild_id is not None:
            stmt = stmt.where(UsageEvent.guild_id == guild_id)
        async with self._sessions() as session:
            return float((await session.execute(stmt)).scalar_one())

    async def cost_by_model_since(self, since: datetime) -> dict[str, float]:
        """從 `since` 起各模型的花費（USD），不含工具的使用紀錄（`purpose='tool'`）。"""
        stmt = (
            select(UsageEvent.model, func.sum(UsageEvent.cost_usd))
            .where(UsageEvent.purpose != "tool", UsageEvent.created_at >= since)
            .group_by(UsageEvent.model)
        )
        async with self._sessions() as session:
            return {model: float(cost) for model, cost in (await session.execute(stmt)).all()}
