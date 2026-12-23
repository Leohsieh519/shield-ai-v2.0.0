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
試用活動結束時、結束前 3 天也各說明一次。
`user_profiles.billing_notice` 記上次說明的時間，不記等級：角色與伺服器的授予只在那個伺服器有效，
同一個人在不同地方的等級本來就可能不同，比較等級會把換地方誤認成到期。

**試用活動**：正式計費時，符合資格的人提問或打開 `/模型` 就自動領取，優惠到活動結束為止。
暫時升級和授予的等級取最高的；每天多給的點數、扣點折扣同一種只取最好的一個，不累加。

**重置**：今天的點數從重置的時間重新計算；預算、速率限制、工具次數不變。只有正式計費時能用。
Developer 可以立即重置，或送重置卡讓使用者自己用。
"""

import math
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal

from shield_ai.control.quotas import TAIPEI
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import Change
from shield_ai.storage.campaigns import CampaignInfo, CampaignRepo, Claim
from shield_ai.storage.resets import Card, ResetRepo
from shield_ai.storage.tiers import Grant, TierInfo, TierRepo
from shield_ai.storage.usage import UsageRepo

BILLING_MODE = "billing_mode"

HOW_TO_GET_MORE = "用 `/模型` 看各模型扣幾點與今天剩下的點數，需要更多請聯絡開發者"

REMIND = timedelta(days=3)
"""活動結束前多久提醒一次。"""
MAX_CARDS = 100
"""一次最多送幾張重置卡。"""
MAX_ENDING = 2
"""一次最多提醒幾個快結束的活動：頁尾的字數有限。"""
MAX_BONUS = 1_000_000
"""試用活動每天最多多給幾點。"""
MAX_BANNER = 80
"""公告的字數：回答卡頁尾一行放得下。"""
NO_CARD = "這張重置卡已經用過或過期了。"
NOTHING_TO_RESET = "你今天還沒扣過點數，先把重置卡留著。"
RESET_NEEDS_PAID = "現在是試用期，不扣點數，沒有東西可以重置。"
CARDS_NEED_PAID = "現在是試用期，不需要用重置卡。"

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


def points_for(multiplier: float, discount: int = 0) -> int:
    """一個回合扣幾點（單位 0.1 點），`discount` 是減少的百分比。

    先 round 掉浮點誤差，0.7 × 10 才不會進位成 8。
    """
    return math.ceil(round(multiplier * 10 * (100 - discount) / 100, 6))


@dataclass(frozen=True, slots=True)
class Allowance:
    """正式計費時，一位使用者現在的等級與點數。"""

    tier: TierInfo
    tiers: tuple[str, ...]
    """這個等級用得到的 `min_tier`：自己和更低的等級。"""
    used: int
    """今天扣的點數，單位 0.1 點。"""
    bonus: int = 0
    """試用活動每天多給的點數。"""
    discount: int = 0
    """試用活動少扣的百分比。"""
    claims: tuple[Claim, ...] = ()
    """領了、還沒到期的試用活動。"""

    @property
    def banners(self) -> list[str]:
        """活動的公告，快結束的在前。"""
        return [c.banner for c in sorted(self.claims, key=lambda c: c.expires_at) if c.banner]

    @property
    def daily_points(self) -> int:
        """今天總共的點數；0 = 不限。"""
        return self.tier.daily_points and self.tier.daily_points + self.bonus

    def cost(self, multiplier: float) -> int:
        """用這個倍率的模型回答一次扣幾點（單位 0.1 點）。"""
        return points_for(multiplier, self.discount)

    def allows(self, min_tier: str | None) -> bool:
        return min_tier is None or min_tier in self.tiers

    def affords(self, points: int) -> bool:
        return points == 0 or self.daily_points == 0 or points <= self.left

    @property
    def left(self) -> int:
        """今天剩下的點數，單位 0.1 點；不限時沒有意義。"""
        return max(self.daily_points * 10 - self.used, 0)

    def answers(self, multiplier: float) -> int | None:
        """這個倍率的模型大約還能回答幾次；None 是不限（等級不限，或這個模型不扣點）。"""
        cost = self.cost(multiplier)
        return None if self.daily_points == 0 or cost == 0 else self.left // cost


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


def _best(claims: Collection[Claim], benefit: str) -> int:
    return max((c.amount for c in claims if c.benefit == benefit), default=0)


def _was_better(claim: Claim, now: Allowance) -> bool:
    """這個優惠結束之後，使用者真的變少了。"""
    if claim.benefit == "tier":
        return claim.tier is not None and claim.tier.rank > now.tier.rank
    if claim.benefit == "points_bonus":
        return now.daily_points != 0 and claim.amount > now.bonus
    if claim.benefit == "reset_card":
        return False  # 卡片有自己的期限，活動結束不影響
    return now.daily_points != 0 and claim.amount > now.discount


def _with_scope(info: CampaignInfo) -> CampaignInfo:
    """檢查對象，清掉這種對象用不到的欄位。"""
    if info.scope == "all":
        return replace(info, scope_id=None, new_user_days=None)
    if info.scope == "new_users":
        if not info.new_user_days or info.new_user_days < 1:
            raise ValueError("請填新使用者的天數（至少 1 天）")
        return replace(info, scope_id=None)
    if info.scope not in ("guild", "role") or not info.scope_id:
        raise ValueError("請填伺服器或角色的 ID")
    return replace(info, new_user_days=None)


def _with_offer(info: CampaignInfo) -> CampaignInfo:
    """檢查優惠，清掉這種優惠用不到的欄位。"""
    if info.benefit == "tier":
        if info.tier_id is None:
            raise ValueError("請選要暫時升級成哪個等級")
        return replace(info, amount=None, card_days=None)
    limits = {
        "points_bonus": (MAX_BONUS, "每天多給的點數"),
        "multiplier_discount": (99, "少扣的百分比"),
        "reset_card": (MAX_CARDS, "重置卡的張數"),
    }
    if info.benefit not in limits:
        raise ValueError("請設定優惠")
    maximum, label = limits[info.benefit]
    if info.amount is None or not 1 <= info.amount <= maximum:
        raise ValueError(f"{label}要在 1 到 {maximum} 之間")
    if info.benefit != "reset_card":
        return replace(info, tier_id=None, card_days=None)
    if info.card_days is not None and info.card_days < 1:
        raise ValueError("重置卡的有效天數至少要 1 天")
    return replace(info, tier_id=None)


class Billing:
    def __init__(
        self,
        settings: AccessRepo,
        tiers: TierRepo,
        usage: UsageRepo,
        campaigns: CampaignRepo,
        resets: ResetRepo,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._settings = settings
        self._tiers = tiers
        self._usage = usage
        self._campaigns = campaigns
        self._resets = resets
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
        """這位使用者在這個地方的等級與點數；試用期是 None。有可以領的試用活動時先領。"""
        if (await self.status()).mode is BillingMode.TRIAL:
            return None
        await self._claim(user_id, guild_id, role_ids)
        claims = await self._campaigns.active(user_id, self._clock())
        tier = await self.tier_of(user_id, guild_id, role_ids)
        # 一樣高時用原本的等級
        for c in claims:
            if c.tier is not None and c.tier.rank > tier.rank:
                tier = c.tier
        lower = tuple(t.id for t in await self._tiers.tiers() if t.rank <= tier.rank)
        since = await self._usage.counted_from(user_id, self._today())
        return Allowance(
            tier,
            lower,
            await self._usage.points_since(user_id, since),
            bonus=_best(claims, "points_bonus"),
            discount=_best(claims, "multiplier_discount"),
            claims=tuple(claims),
        )

    async def _claim(self, user_id: int, guild_id: int | None, role_ids: Collection[int]) -> None:
        now = self._clock()
        for campaign in await self._campaigns.claimable(user_id, guild_id, role_ids, now):
            if campaign.new_user_days is not None:
                first = await self._usage.first_use(user_id)
                if first is not None and now - first >= timedelta(days=campaign.new_user_days):
                    continue
            await self._campaigns.claim(campaign.id, user_id, now)

    async def tier_of(
        self, user_id: int, guild_id: int | None, role_ids: Collection[int]
    ) -> TierInfo:
        """授予的等級（不含試用活動的暫時升級）。"""
        targets = _targets(user_id, guild_id, role_ids)
        granted = await self._tiers.granted(targets, self._clock())
        if granted:
            return granted[0]
        for tier in await self._tiers.tiers():
            if tier.is_default:
                return tier
        raise LookupError("還沒有建立等級")

    def _today(self) -> datetime:
        local = self._clock().astimezone(TAIPEI)
        return local.replace(hour=0, minute=0, second=0, microsecond=0)

    # ── 試用活動 ──

    async def campaigns(self, limit: int) -> list[CampaignInfo]:
        """新建立的在前。"""
        return await self._campaigns.campaigns(limit)

    async def save_campaign(self, info: CampaignInfo, *, actor_id: int) -> int:
        """新增或修改，回傳 id；規則不符時丟 `ValueError`（訊息可以給使用者看）。

        已經領的人不受影響：優惠不能再改，結束時間照領取當時的。
        """
        now = self._clock()
        if not info.name:
            raise ValueError("請填活動的名稱")
        if info.ends_at <= max(info.starts_at, now):
            raise ValueError("結束時間要在開始時間與現在之後")
        if info.banner_text and (len(info.banner_text) > MAX_BANNER or "\n" in info.banner_text):
            raise ValueError(f"公告要在一行、{MAX_BANNER} 字以內")
        if info.max_users < 0:
            raise ValueError("名額不能小於 0（0 = 不限）")
        info = _with_offer(_with_scope(info))
        return await self._campaigns.save(info, actor_id=actor_id, now=now)

    async def enable_campaign(self, campaign_id: int, enabled: bool, *, actor_id: int) -> None:
        await self._campaigns.set_enabled(
            campaign_id, enabled, actor_id=actor_id, now=self._clock()
        )

    # ── 重置 ──

    async def reset(self, user_id: int | None, *, actor_id: int, reason: str | None) -> None:
        """立即重置這位使用者；None 是所有人。試用期丟 `ValueError`（訊息可以給使用者看）。"""
        if (await self.status()).mode is BillingMode.TRIAL:
            raise ValueError(RESET_NEEDS_PAID)
        target = "all" if user_id is None else f"user:{user_id}"
        change = Change(actor_id, "usage.reset", target, reason)
        await self._resets.reset(user_id, change=change, now=self._clock())

    async def give_cards(
        self, user_id: int, count: int, *, days: int | None, actor_id: int, reason: str | None
    ) -> None:
        """送重置卡；`days` 是幾天內有效，None 是不會過期。"""
        if not 1 <= count <= MAX_CARDS:
            raise ValueError(f"張數要在 1 到 {MAX_CARDS} 之間")
        if days is not None and days < 1:
            raise ValueError("有效天數至少要 1 天")
        now = self._clock()
        await self._resets.give(
            user_id,
            count,
            None if days is None else now + timedelta(days=days),
            change=Change(actor_id, "reset_card.give", f"user:{user_id}", reason),
            now=now,
        )

    async def cards(self, user_id: int) -> Sequence[Card]:
        """還能用的重置卡，快到期的在前。"""
        return await self._resets.cards(user_id, self._clock())

    async def use_card(self, user_id: int, card_id: int) -> None:
        """用掉這一張並重置；不能用時丟 `ValueError`（訊息可以給使用者看），卡片不會少。"""
        if (await self.status()).mode is BillingMode.TRIAL:
            raise ValueError(CARDS_NEED_PAID)
        result = await self._resets.use(user_id, card_id, self._today(), self._clock())
        if result == "gone":
            raise ValueError(NO_CARD)
        if result == "nothing_to_reset":
            raise ValueError(NOTHING_TO_RESET)

    # ── 告知一次 ──

    async def explanation(
        self,
        user_id: int,
        guild_id: int | None,
        role_ids: Collection[int],
        allowance: Allowance,
    ) -> Explanation | None:
        """正式計費時還沒告訴使用者的變化；`allowance` 是現在的。顯示之後要呼叫 `explained`。"""
        tier = allowance.tier
        now = self._clock()
        since = await self._tiers.explained_at(user_id)
        head, ending = None, []
        if since is None:
            head = f"現在是正式計費：你的等級是「{tier.name}」"
        else:
            targets = _targets(user_id, guild_id, role_ids)
            expired = await self._tiers.expired(targets, since, now)
            ended = await self._campaigns.ended(user_id, since, now)
            # 還有一樣好或更好的等級、優惠時，到期沒有影響
            lost = [c for c in ended if _was_better(c, allowance)]
            if expired and expired[0].rank > tier.rank:
                head = f"你的「{expired[0].name}」等級已到期，現在是「{tier.name}」"
            elif lost:
                head = f"「{lost[0].name}」活動已結束，現在是「{tier.name}」"
            # 上次說明之後才進入最後幾天的才提醒，所以只會提醒一次；重置卡有自己的期限
            ending = [
                f"「{c.name}」活動到 {c.expires_at.astimezone(TAIPEI):%m/%d %H:%M} 結束"
                for c in allowance.claims
                if since < c.expires_at - REMIND <= now and c.benefit != "reset_card"
            ]
        lines = []
        if head is not None:
            daily = allowance.daily_points
            points = f"每天 {daily} 點" if daily else "點數不限"
            lines = [f"{head}，{points}", HOW_TO_GET_MORE]
        lines += ending[:MAX_ENDING]
        return Explanation("\n".join(lines), now) if lines else None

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
