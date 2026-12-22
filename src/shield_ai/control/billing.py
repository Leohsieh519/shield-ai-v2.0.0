"""計費模式與等級（05 §4、M5、M7，P3-7、#318）。

**計費模式**存在 `runtime_settings` 的 `billing_mode`，值是
`{"mode": "trial" | "paid", "next": {"mode": ..., "at": ISO 時間} | None}`；沒設定就是試用期。
**排程在讀取時比對**，不用排程器：`next.at` 到了就算已經切換。

**等級**：本人、角色、伺服器的授予中，沒過期且 `rank` 最高的；都沒有就用預設等級。
角色只看訊息所在伺服器的（`InboundMessage.role_ids`），所以角色授予在私訊不算。

讀不到、值看不懂或沒有等級時丟例外，不當成試用期或不限（fail-closed）。誰能操作由呼叫端檢查。

**點數**：每回合固定扣模型的倍率，無條件進位到 0.1 點；內部與 `usage_events.points` 都用 0.1 點
為單位的整數。台灣時間午夜重新計算。回合怎麼套用見 `agent/billing.py`。

**告知一次**：切到正式計費後第一次使用，或等級到期後第一次使用時，說明現在的等級與點數。
`user_profiles.billing_notice` 記上次說明的時間，不記等級：角色與伺服器的授予只在那個伺服器有效，
同一個人在不同地方的等級本來就可能不同，比較等級會把換地方誤認成到期。
"""

import math
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from shield_ai.control.quotas import TAIPEI
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import Change
from shield_ai.storage.tiers import Grant, TierInfo, TierRepo
from shield_ai.storage.usage import UsageRepo

BILLING_MODE = "billing_mode"

HOW_TO_GET_MORE = "用 `/模型` 看各模型扣幾點與今天剩下的點數，需要更多請聯絡開發者"

TargetType = Literal["user", "role", "guild"]


class BillingMode(StrEnum):
    TRIAL = "trial"
    PAID = "paid"


@dataclass(frozen=True, slots=True)
class Scheduled:
    mode: BillingMode
    at: datetime


@dataclass(frozen=True, slots=True)
class BillingStatus:
    mode: BillingMode
    next: Scheduled | None = None


def points_for(multiplier: float) -> int:
    """一個回合扣幾點（單位 0.1 點）。先 round 掉浮點誤差，0.7 × 10 才不會進位成 8。"""
    return math.ceil(round(multiplier * 10, 6))


@dataclass(frozen=True, slots=True)
class Allowance:
    """正式計費時，一位使用者現在的等級與點數。"""

    tier: TierInfo
    tiers: tuple[str, ...]
    """這個等級用得到的 `min_tier`：自己和更低的等級。"""
    used: int
    """今天扣的點數，單位 0.1 點。"""

    def allows(self, min_tier: str | None) -> bool:
        return min_tier is None or min_tier in self.tiers

    def affords(self, points: int) -> bool:
        return self.tier.daily_points == 0 or self.used + points <= self.tier.daily_points * 10


@dataclass(frozen=True, slots=True)
class Explanation:
    text: str
    at: datetime
    """依哪個時間點的狀態寫的。"""


def _targets(
    user_id: int, guild_id: int | None, role_ids: Collection[int]
) -> list[tuple[str, int]]:
    """授予給這些對象時，這位使用者在這個地方用得到。"""
    targets = [("user", user_id), *(("role", role_id) for role_id in role_ids)]
    if guild_id is not None:
        targets.append(("guild", guild_id))
    return targets


class Billing:
    def __init__(
        self,
        settings: AccessRepo,
        tiers: TierRepo,
        usage: UsageRepo,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._tiers = tiers
        self._usage = usage
        self._clock = clock

    # ── 計費模式 ──

    async def status(self) -> BillingStatus:
        value = (await self._settings.runtime([BILLING_MODE])).get(BILLING_MODE)
        if value is None:
            return BillingStatus(BillingMode.TRIAL)
        mode, planned = BillingMode(value["mode"]), value["next"]
        if planned is None:
            return BillingStatus(mode)
        following = Scheduled(BillingMode(planned["mode"]), datetime.fromisoformat(planned["at"]))
        if following.at <= self._clock():
            return BillingStatus(following.mode)
        return BillingStatus(mode, following)

    async def switch(self, mode: BillingMode, *, actor_id: int, reason: str | None) -> None:
        """立即切換，並取消還沒到的排程。"""
        await self._write(BillingStatus(mode), actor_id, reason)

    async def schedule(
        self, mode: BillingMode, at: datetime, *, actor_id: int, reason: str | None
    ) -> None:
        """`at`（要有時區）到了才切換；已經有排程時覆蓋。"""
        if at <= self._clock():
            raise ValueError("排程時間要在現在之後")
        current = (await self.status()).mode
        await self._write(BillingStatus(current, Scheduled(mode, at)), actor_id, reason)

    async def _write(self, status: BillingStatus, actor_id: int, reason: str | None) -> None:
        planned = status.next
        # 沒有等級就切到正式計費，所有人都會不能用
        if BillingMode.PAID in (status.mode, planned and planned.mode) and not (
            await self._tiers.tiers()
        ):
            raise ValueError("要先建立等級，才能切換到正式計費")
        value: dict[str, Any] = {
            "mode": status.mode.value,
            "next": planned and {"mode": planned.mode.value, "at": planned.at.isoformat()},
        }
        change = Change(actor_id, "billing.set", f"runtime:{BILLING_MODE}", reason)
        await self._settings.set_runtime(
            BILLING_MODE, value, change=change, now=self._clock(), only_if=lambda old: old != value
        )

    # ── 等級 ──

    async def allowance(
        self, user_id: int, guild_id: int | None, role_ids: Collection[int]
    ) -> Allowance | None:
        """這位使用者在這個地方的等級與點數；試用期是 None。"""
        if (await self.status()).mode is BillingMode.TRIAL:
            return None
        tier = await self.tier_of(user_id, guild_id, role_ids)
        lower = tuple(t.id for t in await self._tiers.tiers() if t.rank <= tier.rank)
        day = self._clock().astimezone(TAIPEI).replace(hour=0, minute=0, second=0, microsecond=0)
        return Allowance(tier, lower, await self._usage.points_since(user_id, day))

    async def tier_of(
        self, user_id: int, guild_id: int | None, role_ids: Collection[int]
    ) -> TierInfo:
        targets = _targets(user_id, guild_id, role_ids)
        granted = await self._tiers.granted(targets, self._clock())
        if granted:
            return granted[0]
        for tier in await self._tiers.tiers():
            if tier.is_default:
                return tier
        raise LookupError("還沒有建立等級")

    # ── 告知一次 ──

    async def explanation(
        self, user_id: int, guild_id: int | None, role_ids: Collection[int], tier: TierInfo
    ) -> Explanation | None:
        """正式計費時還沒告訴使用者的變化；`tier` 是現在的等級。顯示之後要呼叫 `explained`。"""
        now = self._clock()
        since = await self._tiers.explained_at(user_id)
        if since is None:
            head = f"現在是正式計費：你的等級是「{tier.name}」"
        else:
            targets = _targets(user_id, guild_id, role_ids)
            expired = await self._tiers.expired(targets, since, now)
            # 還有一樣高或更高的等級時，到期沒有影響
            if not expired or expired[0].rank <= tier.rank:
                return None
            head = f"你的「{expired[0].name}」等級已到期，現在是「{tier.name}」"
        points = f"每天 {tier.daily_points} 點" if tier.daily_points else "點數不限"
        return Explanation(f"{head}，{points}\n{HOW_TO_GET_MORE}", now)

    async def explained(self, user_id: int, at: datetime) -> None:
        """使用者看到說明了；`at` 是 `Explanation.at`，之後到期的才會再告知。"""
        await self._tiers.set_explained(user_id, at)

    async def forget_explained(self, user_id: int) -> None:
        """試用期使用時呼叫：之後再切到正式計費要重新說明。"""
        if await self._tiers.explained_at(user_id) is not None:
            await self._tiers.clear_explained(user_id)

    async def tiers(self) -> list[TierInfo]:
        """由低到高。"""
        return await self._tiers.tiers()

    async def save_tier(self, tier: TierInfo, *, actor_id: int) -> TierInfo:
        """新增或修改；第一個等級一定是預設。規則不符時丟 `ValueError`（訊息可以給使用者看）。"""
        if tier.daily_points < 0:
            raise ValueError("每天的點數不能小於 0（0 = 不限）")
        change = Change(actor_id, "tier.set", f"tier:{tier.id}", None)
        return await self._tiers.save_tier(tier, change=change, now=self._clock())

    async def delete_tier(self, tier_id: str, *, actor_id: int) -> None:
        """預設、還有授予或有模型要求的等級不能刪，丟 `ValueError`。"""
        change = Change(actor_id, "tier.delete", f"tier:{tier_id}", None)
        await self._tiers.delete_tier(tier_id, change=change, now=self._clock())

    # ── 授予 ──

    async def grants(self) -> list[Grant]:
        return await self._tiers.grants(self._clock())

    async def grant(
        self,
        target_type: TargetType,
        target_id: int,
        tier_id: str,
        *,
        actor_id: int,
        guild_id: int | None = None,
        expires_at: datetime | None = None,
    ) -> None:
        """`guild_id` 只有角色要填；`expires_at` 是 None 時永久。已經有同一個等級時改到期時間。"""
        now = self._clock()
        if expires_at is not None and expires_at <= now:
            raise ValueError("到期時間要在現在之後")
        await self._tiers.add_grant(
            target_type,
            target_id,
            tier_id,
            guild_id=guild_id,
            expires_at=expires_at,
            change=Change(actor_id, "tier.grant", f"{target_type}:{target_id}", None),
            now=now,
        )

    async def revoke(self, grant_id: int, *, actor_id: int) -> None:
        await self._tiers.remove_grant(grant_id, actor_id=actor_id, now=self._clock())
