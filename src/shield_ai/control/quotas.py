"""試用期的總量上限（05 §4 模式 A、02 §3.4）。

- 每人每日回合數、全域每日 / 每月預算（USD）。「一天」「一個月」以台灣時間計算。
- 回合開始前檢查；超過就不呼叫模型。
- 達 80% 時記 warning（私訊 Owner 之後做）；達 100% 停止服務（降級到 `fast` 要等 Router）。
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone

import structlog

from shield_ai.storage.usage import UsageRepo

log = structlog.get_logger(__name__)

TAIPEI = timezone(timedelta(hours=8))
WARN_RATIO = 0.8


class TrialQuota:
    def __init__(
        self,
        repo: UsageRepo,
        *,
        daily_turns_per_user: int,
        daily_budget_usd: float,
        monthly_budget_usd: float,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._daily_turns = daily_turns_per_user
        self._daily_budget = daily_budget_usd
        self._monthly_budget = monthly_budget_usd
        self._clock = clock

    def _today(self) -> datetime:
        local = self._clock().astimezone(TAIPEI)
        return local.replace(hour=0, minute=0, second=0, microsecond=0)

    async def turns_today(self, user_id: int) -> tuple[int, int]:
        """`(今天用了幾個回合, 每日上限)`，台灣時間午夜重新計算（`/模型` 顯示用）。"""
        return await self._repo.turns_since(user_id, self._today()), self._daily_turns

    async def check(self, user_id: int) -> str | None:
        """可以開始新回合就回傳 None，否則回傳給使用者看的原因。"""
        day = self._today()
        month = day.replace(day=1)

        turns = await self._repo.turns_since(user_id, day)
        if turns >= self._daily_turns:
            return (
                f"你今天已經問了 {turns} 次，達到每日上限 {self._daily_turns} 次。"
                "台灣時間午夜後會重新計算。"
            )
        if await self._over_budget("daily", day, self._daily_budget):
            return "今天的服務額度已經用完，台灣時間午夜後會恢復。"
        if await self._over_budget("monthly", month, self._monthly_budget):
            return "這個月的服務額度已經用完，下個月 1 日會恢復。"
        return None

    async def _over_budget(self, period: str, since: datetime, budget: float) -> bool:
        spent = await self._repo.cost_since(since)
        if spent >= budget:
            log.warning(
                "budget_exhausted", period=period, spent_usd=round(spent, 4), budget_usd=budget
            )
            return True
        if spent >= budget * WARN_RATIO:
            log.warning(
                "budget_warning", period=period, spent_usd=round(spent, 4), budget_usd=budget
            )
        return False
