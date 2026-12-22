"""`campaigns`、`campaign_claims` 的 repository（05 §4 試用活動、#318）。

領取之後優惠跟著使用者，在哪裡用都算；停用活動只停止新的領取。優惠怎麼計算在 `control/billing.py`。
"""

from collections.abc import Collection
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, distinct, exists, func, literal, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import Campaign, CampaignClaim, ResetCard, Tier, UsageEvent
from shield_ai.storage.tiers import TierInfo, tier_info, write_lock
from shield_ai.storage.types import UTCDateTime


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
    expires_at: datetime
    banner: str | None = None


@dataclass(frozen=True, slots=True)
class CampaignInfo:
    """一個活動的設定（`/admin` 用）；欄位的意思見 `models.Campaign`。"""

    name: str
    starts_at: datetime
    ends_at: datetime
    scope: str = "all"
    scope_id: int | None = None
    new_user_days: int | None = None
    benefit: str = ""
    """空的是還沒設定（草稿）。"""
    tier_id: str | None = None
    amount: int | None = None
    card_days: int | None = None
    banner_text: str | None = None
    max_users: int = 0
    enabled: bool = True
    id: int | None = None
    """None 是還沒建立。"""
    claimed: int = 0
    """幾個人領了。"""

    @property
    def offer(self) -> tuple[str, str | None, int | None, int | None]:
        """優惠的種類與內容：有人領了之後不能改。"""
        return self.benefit, self.tier_id, self.amount, self.card_days


SETTINGS = (
    "name",
    "scope",
    "scope_id",
    "new_user_days",
    "benefit",
    "tier_id",
    "amount",
    "card_days",
    "starts_at",
    "ends_at",
    "banner_text",
    "max_users",
)
"""`save` 會寫入的欄位；`enabled` 另外用 `set_enabled`，修改活動時不會不小心重新啟用。"""


@dataclass(frozen=True, slots=True)
class CampaignStats:
    """活動成效（`/admin` 狀態頁）。"""

    name: str
    ends_at: datetime
    claimed: int
    stayed: int
    """優惠到期之後還有使用的人數。"""
    cost_usd: float
    """領取的人從領取到到期的費用；同時參加兩個活動時兩邊都算。"""


class CampaignRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def campaigns(self, limit: int) -> list[CampaignInfo]:
        """新建立的在前。"""
        async with self._sessions() as session:
            rows = await session.execute(
                select(Campaign, _taken()).order_by(Campaign.id.desc()).limit(limit)
            )
            return [_info(row, claimed) for row, claimed in rows]

    async def stats(self, limit: int) -> list[CampaignStats]:
        """最近幾個有人領取的活動，新建立的在前。"""
        used = and_(
            UsageEvent.user_id == CampaignClaim.user_id,
            UsageEvent.created_at >= CampaignClaim.claimed_at,
        )
        after = UsageEvent.created_at >= CampaignClaim.expires_at
        # 背景的記憶工作不算使用者又用了一次
        stayed = case((and_(after, UsageEvent.purpose != "memory"), CampaignClaim.user_id))
        async with self._sessions() as session:
            rows = await session.execute(
                select(
                    Campaign.name,
                    Campaign.ends_at,
                    func.count(distinct(CampaignClaim.user_id)),
                    func.count(distinct(stayed)),
                    func.coalesce(func.sum(case((~after, UsageEvent.cost_usd), else_=0.0)), 0.0),
                )
                .join(CampaignClaim, CampaignClaim.campaign_id == Campaign.id)
                .outerjoin(UsageEvent, used)
                .group_by(Campaign.id)
                .order_by(Campaign.id.desc())
                .limit(limit)
            )
            return [CampaignStats(*row) for row in rows]

    async def save(self, info: CampaignInfo, *, actor_id: int, now: datetime) -> int:
        """新增（`id` 是 None）或修改，回傳 id；有人領了之後不能改優惠，丟 `ValueError`。"""
        async with self._sessions.begin() as session:
            await write_lock(session)
            if info.tier_id is not None and await session.get(Tier, info.tier_id) is None:
                raise ValueError("這個等級已經不存在")
            old = None
            if info.id is None:
                row = Campaign(enabled=True)
                session.add(row)
            else:
                row = await session.get_one(Campaign, info.id)
                claimed = await session.scalar(select(_taken()).where(Campaign.id == info.id)) or 0
                old = _info(row, claimed)
                if claimed and old.offer != info.offer:
                    raise ValueError("已經有人領取，不能再改優惠；請停用這個活動、另外開一個")
            for name in SETTINGS:
                setattr(row, name, getattr(info, name))
            await session.flush()
            new = _info(row, 0)
            if old is None or _json(old) != _json(new):
                change = Change(actor_id, "campaign.set", f"campaign:{row.id}", None)
                add_audit(session, change, old and _json(old), _json(new), now)
            return row.id

    async def set_enabled(
        self, campaign_id: int, enabled: bool, *, actor_id: int, now: datetime
    ) -> None:
        """停用只停止新的領取，領了的人不受影響。"""
        async with self._sessions.begin() as session:
            await write_lock(session)
            row = await session.get_one(Campaign, campaign_id)
            if row.enabled == enabled:
                return
            row.enabled = enabled
            change = Change(actor_id, "campaign.enable", f"campaign:{campaign_id}", None)
            add_audit(session, change, {"enabled": not enabled}, {"enabled": enabled}, now)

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
        """名額在同一句 INSERT 裡檢查，同時領取也不會超過；滿了或已經領過時不做事。

        送重置卡的活動在同一個交易裡發卡，不會只領到一半。
        """
        source = select(
            Campaign.id, literal(user_id), literal(now, UTCDateTime()), Campaign.ends_at
        ).where(Campaign.id == campaign_id, _open(now))
        stmt = (
            insert(CampaignClaim)
            .from_select(["campaign_id", "user_id", "claimed_at", "expires_at"], source)
            .on_conflict_do_nothing()
            .returning(CampaignClaim.campaign_id)
        )
        async with self._sessions.begin() as session:
            if await session.scalar(stmt) is None:
                return
            row = await session.get_one(Campaign, campaign_id)
            if row.benefit != "reset_card":
                return
            until = None if row.card_days is None else now + timedelta(days=row.card_days)
            session.add_all(
                ResetCard(
                    user_id=user_id, campaign_id=campaign_id, created_at=now, expires_at=until
                )
                for _ in range(row.amount or 0)
            )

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
                select(Campaign, Tier, CampaignClaim.expires_at)
                .join(CampaignClaim, CampaignClaim.campaign_id == Campaign.id)
                .outerjoin(Tier, Tier.id == Campaign.tier_id)
                .where(CampaignClaim.user_id == user_id, when)
                .order_by(CampaignClaim.expires_at.desc(), Campaign.id)
            )
            return [
                Claim(
                    c.name,
                    c.benefit,
                    c.amount or 0,
                    None if t is None else tier_info(t),
                    expires_at,
                    c.banner_text,
                )
                for c, t, expires_at in rows
            ]


def _info(row: Campaign, claimed: int) -> CampaignInfo:
    settings = {name: getattr(row, name) for name in SETTINGS}
    return CampaignInfo(**settings, enabled=row.enabled, id=row.id, claimed=claimed)


def _json(info: CampaignInfo) -> dict[str, Any]:
    """稽核用；領取人數不是設定，不記。"""
    data = asdict(info)
    del data["claimed"], data["id"]
    return data | {"starts_at": info.starts_at.isoformat(), "ends_at": info.ends_at.isoformat()}


def _taken() -> Any:
    """這個活動已經領了幾個人。"""
    return (
        select(func.count())
        .select_from(CampaignClaim)
        .where(CampaignClaim.campaign_id == Campaign.id)
        .correlate(Campaign)
        .scalar_subquery()
    )


def _open(now: datetime) -> Any:
    """進行中、還有名額。"""
    return and_(
        Campaign.enabled,
        Campaign.starts_at <= now,
        Campaign.ends_at > now,
        or_(Campaign.max_users == 0, _taken() < Campaign.max_users),
    )
