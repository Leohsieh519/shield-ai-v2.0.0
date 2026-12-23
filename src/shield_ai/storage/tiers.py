"""`tiers`、`tier_grants` 與 `user_profiles.billing_notice` 的 repository（05 §4 模式 B、#318）。

只負責讀寫與「有等級時剛好一個預設」；判斷規則在 `control/billing.py`。
等級與授予的寫入都和稽核在同一個交易裡（`add_audit`），沒有實際變更時不寫。
"""

from collections.abc import Collection
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import delete, or_, select, tuple_, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import Campaign, CampaignClaim, Model, Tier, TierGrant, UserProfile


@dataclass(frozen=True, slots=True)
class TierInfo:
    id: str
    name: str
    rank: int
    points: int
    """每個週期的點數；0 = 不限。"""
    is_default: bool
    period: str = "day"
    """`day`、`week` 或 `month`。"""
    window_points: int = 0
    """短時間上限：每 `window_hours` 小時最多幾點；0 = 沒有。"""
    window_hours: int = 0


@dataclass(frozen=True, slots=True)
class Grant:
    id: int
    target_type: str
    """`user`、`role` 或 `guild`。"""
    target_id: int
    guild_id: int | None
    tier_id: str
    expires_at: datetime | None

    def as_json(self) -> dict[str, Any]:
        """稽核日誌的舊值 / 新值；對象已經在稽核的 `target`。"""
        return {
            "tier_id": self.tier_id,
            "guild_id": self.guild_id,
            "expires_at": None if self.expires_at is None else self.expires_at.isoformat(),
        }


def tier_info(row: Tier) -> TierInfo:
    return TierInfo(
        row.id,
        row.name,
        row.rank,
        row.points,
        row.is_default,
        row.period,
        row.window_points,
        row.window_hours,
    )


def _grant(row: TierGrant) -> Grant:
    return Grant(row.id, row.target_type, row.target_id, row.guild_id, row.tier_id, row.expires_at)


async def write_lock(session: AsyncSession) -> None:
    """不改內容的 UPDATE：先取得寫入鎖，之後讀到的才是最新的（同 `AccessRepo.set_runtime`）。"""
    await session.execute(update(Tier).values(id=Tier.id))


class TierRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    # ── tiers ──

    async def tiers(self) -> list[TierInfo]:
        """由低到高。"""
        async with self._sessions() as session:
            rows = await session.scalars(select(Tier).order_by(Tier.rank, Tier.id))
            return [tier_info(r) for r in rows]

    async def save_tier(self, tier: TierInfo, *, change: Change, now: datetime) -> TierInfo:
        """新增或修改。第一個等級一定是預設；設成預設時取消原本的預設。

        不能直接取消預設（要改設另一個等級為預設），丟 `ValueError`。
        """
        async with self._sessions.begin() as session:
            await write_lock(session)
            row = await session.get(Tier, tier.id)
            old = None if row is None else tier_info(row)
            has_default = await session.scalar(select(Tier.id).where(Tier.is_default)) is not None
            if not has_default:
                tier = replace(tier, is_default=True)
            elif old is not None and old.is_default and not tier.is_default:
                raise ValueError("要取消預設，請把另一個等級設成預設")
            if tier == old:
                return tier
            if tier.is_default:
                await session.execute(
                    update(Tier).where(Tier.id != tier.id).values(is_default=False)
                )
            await session.merge(Tier(**asdict(tier)))
            add_audit(session, change, None if old is None else asdict(old), asdict(tier), now)
        return tier

    async def delete_tier(self, tier_id: str, *, change: Change, now: datetime) -> None:
        """預設等級、還有人在用（沒過期的授予、沒結束的活動）或有模型要求的等級不能刪，
        丟 `ValueError`。"""
        async with self._sessions.begin() as session:
            await write_lock(session)
            row = await session.get(Tier, tier_id)
            if row is None:
                return
            if row.is_default:
                raise ValueError("預設等級不能刪除，請先把另一個等級設成預設")
            if await session.scalar(select(Model.id).where(Model.min_tier == tier_id).limit(1)):
                raise ValueError("還有模型要求這個等級，不能刪除")
            active = select(TierGrant.id).where(TierGrant.tier_id == tier_id, _not_expired(now))
            if await session.scalar(active.limit(1)):
                raise ValueError("這個等級還有授予，請先移除")
            in_use = (
                select(Campaign.id)
                .outerjoin(CampaignClaim, CampaignClaim.campaign_id == Campaign.id)
                .where(
                    Campaign.tier_id == tier_id,
                    or_(Campaign.ends_at > now, CampaignClaim.expires_at > now),
                )
            )
            if await session.scalar(in_use.limit(1)):
                raise ValueError("還有沒結束的試用活動使用這個等級，不能刪除")
            await session.execute(delete(TierGrant).where(TierGrant.tier_id == tier_id))
            await session.execute(
                update(Campaign).where(Campaign.tier_id == tier_id).values(tier_id=None)
            )
            await session.delete(row)
            add_audit(session, change, asdict(tier_info(row)), None, now)

    # ── tier_grants ──

    async def granted(self, targets: Collection[tuple[str, int]], now: datetime) -> list[TierInfo]:
        """這些對象（`(target_type, target_id)`）沒過期的授予各是什麼等級，由高到低。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Tier)
                .join(TierGrant, TierGrant.tier_id == Tier.id)
                .where(
                    tuple_(TierGrant.target_type, TierGrant.target_id).in_(list(targets)),
                    _not_expired(now),
                )
                .order_by(Tier.rank.desc(), Tier.id)
            )
            return [tier_info(r) for r in rows]

    async def expired(
        self, targets: Collection[tuple[str, int]], since: datetime, now: datetime
    ) -> list[TierInfo]:
        """這些對象在 `since` 之後到期的授予各是什麼等級，由高到低。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Tier)
                .join(TierGrant, TierGrant.tier_id == Tier.id)
                .where(
                    tuple_(TierGrant.target_type, TierGrant.target_id).in_(list(targets)),
                    TierGrant.expires_at > since,
                    TierGrant.expires_at <= now,
                )
                .order_by(Tier.rank.desc(), Tier.id)
            )
            return [tier_info(r) for r in rows]

    async def grants(self, now: datetime) -> list[Grant]:
        """沒過期的授予，新的在前（`/admin` 列出用）。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(TierGrant).where(_not_expired(now)).order_by(TierGrant.id.desc())
            )
            return [_grant(r) for r in rows]

    async def add_grant(
        self,
        target_type: str,
        target_id: int,
        tier_id: str,
        *,
        guild_id: int | None,
        expires_at: datetime | None,
        change: Change,
        now: datetime,
    ) -> None:
        """同一個對象已經有這個等級時，改成新的到期時間。沒有這個等級時丟 `ValueError`。"""
        async with self._sessions.begin() as session:
            await write_lock(session)
            if await session.get(Tier, tier_id) is None:
                raise ValueError("沒有這個等級")
            row = await session.scalar(
                select(TierGrant).where(
                    TierGrant.target_type == target_type,
                    TierGrant.target_id == target_id,
                    TierGrant.tier_id == tier_id,
                )
            )
            old = None if row is None else _grant(row).as_json()
            if row is None:
                row = TierGrant(target_type=target_type, target_id=target_id, tier_id=tier_id)
                session.add(row)
            elif (row.guild_id, row.expires_at) == (guild_id, expires_at):
                return
            row.guild_id = guild_id
            row.expires_at = expires_at
            row.created_by = change.actor_id
            row.created_at = now
            add_audit(session, change, old, _grant(row).as_json(), now)

    async def remove_grant(self, grant_id: int, *, actor_id: int, now: datetime) -> None:
        async with self._sessions.begin() as session:
            await write_lock(session)
            row = await session.get(TierGrant, grant_id)
            if row is None:
                return
            target = f"{row.target_type}:{row.target_id}"
            await session.delete(row)
            change = Change(actor_id, "tier.revoke", target, None)
            add_audit(session, change, _grant(row).as_json(), None, now)

    # ── user_profiles.billing_notice ──

    async def explained_at(self, user_id: int) -> datetime | None:
        """上次說明計費狀態的時間。"""
        async with self._sessions() as session:
            return await session.scalar(
                select(UserProfile.billing_notice).where(UserProfile.user_id == user_id)
            )

    async def set_explained(self, user_id: int, at: datetime) -> None:
        """只往後改：先開始、後完成的任務不會把時間改回去。"""
        stmt = insert(UserProfile).values(user_id=user_id, billing_notice=at, updated_at=at)
        stmt = stmt.on_conflict_do_update(
            index_elements=[UserProfile.user_id],
            set_={"billing_notice": at},
            where=or_(UserProfile.billing_notice.is_(None), UserProfile.billing_notice < at),
        )
        async with self._sessions.begin() as session:
            await session.execute(stmt)

    async def clear_explained(self, user_id: int) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(UserProfile)
                .where(UserProfile.user_id == user_id)
                .values(billing_notice=None)
            )


def _not_expired(now: datetime) -> Any:
    return or_(TierGrant.expires_at.is_(None), TierGrant.expires_at > now)
