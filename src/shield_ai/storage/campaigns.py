"""`campaigns`、`campaign_claims` 的 repository（05 §4 試用活動、#318）。

領取之後優惠跟著使用者，在哪裡用都算；停用活動只停止新的領取。優惠怎麼計算在 `control/billing.py`。
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, exists, func, literal, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import Campaign, CampaignClaim, Tier
from shield_ai.storage.tiers import TierInfo, tier_info
from shield_ai.storage.types import UTCDateTime

BENEFITS = ("tier", "points_bonus", "multiplier_discount")
"""領取後在活動期間有效的優惠；重置卡是 PR E。"""


@dataclass(frozen=True, slots=True)
class OpenCampaign:
    """這位使用者還沒領、名額還沒滿的活動。"""

    id: int
    new_user_days: int | None
    """只給第一次使用在幾天內的人；None 是不限新使用者。"""


@dataclass(frozen=True, slots=True)
class Claim:
    """領取的優惠；`benefit` 是 `tier` 時看 `tier`，其他看 `amount`。"""

    name: str
    benefit: str
    amount: int
    tier: TierInfo | None


class CampaignRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def claimable(
        self, user_id: int, guild_id: int | None, role_ids: Collection[int], now: datetime
    ) -> list[OpenCampaign]:
        """新使用者的活動由呼叫端再檢查第一次使用的時間。"""
        claimed = exists().where(
            CampaignClaim.campaign_id == Campaign.id, CampaignClaim.user_id == user_id
        )
        scope = or_(
            Campaign.scope.in_(("all", "new_users")),
            and_(Campaign.scope == "guild", Campaign.scope_id == guild_id),
            and_(Campaign.scope == "role", Campaign.scope_id.in_(list(role_ids))),
        )
        async with self._sessions() as session:
            rows = await session.scalars(select(Campaign).where(_open(now), scope, ~claimed))
            return [
                OpenCampaign(r.id, r.new_user_days if r.scope == "new_users" else None)
                for r in rows
            ]

    async def claim(self, campaign_id: int, user_id: int, now: datetime) -> None:
        """名額在同一句 INSERT 裡檢查，同時領取也不會超過；滿了或已經領過時不做事。"""
        source = select(
            Campaign.id, literal(user_id), literal(now, UTCDateTime()), Campaign.ends_at
        ).where(Campaign.id == campaign_id, _open(now))
        stmt = (
            insert(CampaignClaim)
            .from_select(["campaign_id", "user_id", "claimed_at", "expires_at"], source)
            .on_conflict_do_nothing()
        )
        async with self._sessions.begin() as session:
            await session.execute(stmt)

    async def active(self, user_id: int, now: datetime) -> list[Claim]:
        """這位使用者領了、還沒到期的優惠。"""
        return await self._claims(user_id, CampaignClaim.expires_at > now)

    async def ended(self, user_id: int, since: datetime, now: datetime) -> list[Claim]:
        """這位使用者在 `since` 之後到期的優惠。"""
        return await self._claims(
            user_id, and_(CampaignClaim.expires_at > since, CampaignClaim.expires_at <= now)
        )

    async def _claims(self, user_id: int, when: Any) -> list[Claim]:
        async with self._sessions() as session:
            rows = await session.execute(
                select(Campaign, Tier)
                .join(CampaignClaim, CampaignClaim.campaign_id == Campaign.id)
                .outerjoin(Tier, Tier.id == Campaign.tier_id)
                .where(CampaignClaim.user_id == user_id, when)
                .order_by(CampaignClaim.expires_at.desc(), Campaign.id)
            )
            return [
                Claim(c.name, c.benefit, c.amount or 0, None if t is None else tier_info(t))
                for c, t in rows
            ]


def _open(now: datetime) -> Any:
    """進行中、還有名額，而且優惠是這一版會處理的。"""
    taken = (
        select(func.count())
        .select_from(CampaignClaim)
        .where(CampaignClaim.campaign_id == Campaign.id)
        .correlate(Campaign)
        .scalar_subquery()
    )
    return and_(
        Campaign.enabled,
        Campaign.benefit.in_(BENEFITS),
        Campaign.starts_at <= now,
        Campaign.ends_at > now,
        or_(Campaign.max_users == 0, taken < Campaign.max_users),
    )
