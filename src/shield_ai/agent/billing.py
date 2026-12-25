"""正式計費怎麼套用到一個回合（05 §4 模式 B、P3-7、#318）。

回合開始時決定一次，之後的步驟（包括暫停、提問、核准之後）都照同一個決定，
中途切換計費模式或等級到期不影響進行中的任務。試用期的回合沒有 `Charge`，流程和以前一樣。

子 Agent、圖片描述、審查與記憶用系統設定的角色，不另外扣點，也不受使用者的等級限制。
搜尋與生圖每次執行另外扣點，子 Agent 用的也扣在原使用者身上（#584）。
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import structlog

from shield_ai.agent.inbound import InboundMessage
from shield_ai.control.billing import Allowance, Billing, Explanation, clock_text, points_for
from shield_ai.providers.router import Choice

log = structlog.get_logger(__name__)

NO_ALLOWED_MODEL = "你的等級目前沒有可以使用的模型。用 `/模型` 看可以選哪些。"
LOCKED_OUT = "你的等級不能用原本的模型，已改用倍率最低的模型"
CHEAPEST = "剩下的點數不夠，已改用倍率最低的模型"
OUT_OF_POINTS = "剩下的點數不夠再回答一次"
NO_POINTS_FOR_TOOL = (
    "剩下的點數不夠使用這個工具，這次沒有執行。不要再呼叫它，"
    "用已經有的資料完成回答，並告訴使用者點數不夠。"
)
SWITCH = "不想等的話，可以換一家的模型回答這一次。"
SWITCH_TRIAL = f"{SWITCH}現在是試用期，不用點數。"
SWITCH_UNLIMITED = f"{SWITCH}你的等級不限點數。"
SWITCH_PAID = f"{SWITCH}點數照新的模型扣一次（原本 {{:g}} 點）。"
RECOVERS = "，{}（台灣時間）重新計算"
HAS_CARDS = "。你有 {} 張重置卡，可以在 `/模型` 使用"


@dataclass(slots=True)
class Charge:
    """這個回合的計費決定；和 `Turn` 一起存檔。"""

    tiers: tuple[str, ...]
    """可以使用的 `min_tier`。"""
    downgrade: str | None
    """只用倍率最低的模型的原因（顯示在頁尾）；None 是照原本的選擇。"""
    points: int
    """還沒扣的點數（單位 0.1 點）；第一次呼叫模型成功時扣，扣完是 0。"""
    explanation: Explanation | None = None
    """切換模式或等級到期後要告知一次的說明；回答完成時顯示。"""
    discount: int = 0
    """試用活動少扣的百分比。"""
    banner: str | None = None
    """試用活動的公告；回答完成時顯示。"""

    def take(self, used: Choice) -> int:
        """這次要扣的點數。改用倍率比較低的備援時扣備援的，不會扣得比原本的選擇多。"""
        points, self.points = min(self.points, points_for(used.multiplier, self.discount)), 0
        return points


@dataclass(frozen=True, slots=True)
class Offer:
    """排隊時可以改用的模型（#617）。"""

    choice: Choice
    points: int
    """改用之後這個回合扣的點數（單位 0.1 點）。"""
    detail: str
    allowance: Allowance | None


def _recovers(allowance: Allowance, points: int) -> str:
    at = allowance.recovers_at(points)
    return "" if at is None else RECOVERS.format(clock_text(at))


class TurnBilling:
    def __init__(self, billing: Billing, every: Callable[[], Sequence[Choice]]) -> None:
        """`every` 回傳所有可以用的聊天模型（`router.chat_choices`）。"""
        self._billing = billing
        self._every = every

    async def start(
        self, inbound: InboundMessage, choices: Sequence[Choice]
    ) -> Charge | str | None:
        """`choices` 是原本要用的模型。None 是試用期，字串是拒絕的原因；讀不到時丟例外。"""
        user = inbound.user
        allowance = await self._billing.allowance(user.id, inbound.scope.guild_id, user.role_ids)
        if allowance is None:
            await self._billing.forget_explained(user.id)
            return None
        explanation = await self._billing.explanation(
            user.id, inbound.scope.guild_id, user.role_ids, allowance
        )
        charge = Charge(
            allowance.tiers,
            None,
            0,
            explanation,
            allowance.discount,
            next(iter(allowance.banners), None),
        )
        if not choices:
            return charge  # 沒有設定模型：讓 Router 照原本的方式回報
        if not (usable := self.choices(charge, choices)):
            charge.downgrade = LOCKED_OUT
            if not (usable := self.choices(charge, choices)):
                return NO_ALLOWED_MODEL
        points = allowance.cost(usable[0].multiplier)
        if not allowance.affords(points):
            cards = await self._billing.cards(user.id)
            hint = HAS_CARDS.format(len(cards)) if cards else ""
            charge.downgrade = CHEAPEST + _recovers(allowance, points) + hint
            points = allowance.cost(self.choices(charge, choices)[0].multiplier)
            if not allowance.affords(points):
                return OUT_OF_POINTS + _recovers(allowance, points) + hint
        if points:
            await self._billing.use(user.id, allowance)
        charge.points = points
        return charge

    async def offers(
        self, charge: Charge | None, inbound: InboundMessage, current: Choice
    ) -> tuple[str, list[Offer]]:
        """`current` 在排隊：現在有空位、等級與點數也允許的別家模型，和點數的說明（#617）。"""
        others = [c for c in self._every() if c.vendor != current.vendor and not c.busy()]
        if charge is None:
            return SWITCH_TRIAL, [Offer(c, 0, "不用點數", None) for c in others]
        user = inbound.user
        allowance = await self._billing.allowance(
            user.id, inbound.scope.guild_id, user.role_ids, claim=False
        )
        if allowance is None:  # 回合開始後才切回試用期：照原本的規則跑完，不換
            return "", []
        found = []
        for c in others:
            points = points_for(c.multiplier, charge.discount)
            if (c.min_tier is None or c.min_tier in charge.tiers) and allowance.affords(points):
                detail = "不限點數" if allowance.left is None else f"這次扣 {points / 10:g} 點"
                found.append(Offer(c, points, detail, allowance))
        if allowance.left is None:
            return SWITCH_UNLIMITED, found
        return SWITCH_PAID.format(charge.points / 10), found

    async def switch(self, charge: Charge | None, user_id: int, offer: Offer) -> None:
        """改用 `offer`：還沒扣的點數換成新模型的，不會扣兩次。"""
        if charge is None:
            return
        if offer.points and offer.allowance is not None:
            await self._billing.use(user_id, offer.allowance)
        charge.points, charge.downgrade = offer.points, None

    def find(self, key: str) -> Choice | None:
        """現在還能用的模型；回合進行中被停用時是 None。"""
        return next((c for c in self._every() if c.key == key), None)

    async def tool_costs(
        self, charge: Charge, inbound: InboundMessage, prices: Sequence[float]
    ) -> list[int | None]:
        """每次工具呼叫要扣的點數（單位 0.1 點），依序扣；None 是點數不夠。讀不到時丟例外。"""
        user = inbound.user
        costs = [points_for(price, charge.discount) for price in prices]
        if not any(costs):
            return list(costs)
        allowance = await self._billing.allowance(
            user.id, inbound.scope.guild_id, user.role_ids, claim=False
        )
        if allowance is None:  # 任務進行中切回試用期：照原本的規則扣完，不擋
            return list(costs)
        spent = 0
        result: list[int | None] = []
        for cost in costs:
            if allowance.affords(spent + cost):
                spent += cost
                result.append(cost)
            else:
                result.append(None)
        if spent:
            await self._billing.use(user.id, allowance)
        return result

    async def notice(self, charge: Charge, user_id: int) -> str | None:
        """回答完成時顯示的計費說明與活動公告；告知一次的說明在這裡記成已經看過。

        回合失敗時不會走到這裡，下次再說明。
        """
        lines = [] if charge.downgrade is None else [f"🪙 {charge.downgrade}"]
        if charge.explanation is not None:
            lines += [f"🪙 {line}" for line in charge.explanation.text.splitlines()]
            try:
                await self._billing.explained(user_id, charge.explanation.at)
            except Exception as exc:
                # 記不進去只會多說明一次，不能讓做好的回答失敗
                log.warning("billing_notice_not_saved", error=type(exc).__name__)
        if charge.banner is not None:
            lines.append(charge.banner)
        return "\n".join(lines) or None

    def choices(self, charge: Charge, choices: Sequence[Choice]) -> tuple[Choice, ...]:
        """依這個回合的決定，`choices` 裡真的可以用的模型。"""
        source = choices if charge.downgrade is None else self._every()
        allowed = [c for c in source if c.min_tier is None or c.min_tier in charge.tiers]
        if charge.downgrade is not None and allowed:
            lowest = min(c.multiplier for c in allowed)
            allowed = [c for c in allowed if c.multiplier == lowest]
        return tuple(allowed)
