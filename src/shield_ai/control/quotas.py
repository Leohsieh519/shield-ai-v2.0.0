"""試用期的配額（05 §4 模式 A、02 §3.4）。

- 每人每日回合數、全域與伺服器的每日 / 每月預算（USD）、速率限制（請求數 / 分鐘，
  使用者 / 頻道 / 伺服器）。「一天」「一個月」以台灣時間計算。
- 預設值在 `config/default.yaml`；執行期的覆寫存在 `quotas` 資料表（#131）：
  `global` 那一列改所有人的預設，`user` / `channel` / `guild` 那一列只改那一個對象。
  伺服器預算沒有預設（不限），要設定了才有。
- 回合開始前檢查；超過就不呼叫模型。
- 預算達 80% 時呼叫 `on_budget_warning`（每個預算每個期間一次；私訊 Owner 之後做，
  目前記 warning）；達 100% 停止服務（降級到 `fast` 要等 Router）。
- 速率限制只放記憶體（01 §8：單一行程），重啟後重新計算。
"""

import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Literal

import structlog

from shield_ai.storage.audit import Change
from shield_ai.storage.quotas import QuotaRepo
from shield_ai.storage.usage import UsageRepo

log = structlog.get_logger(__name__)

TAIPEI = timezone(timedelta(hours=8))
WARN_RATIO = 0.8
RATE_WINDOW_S = 60.0

QuotaScope = Literal["global", "guild", "channel", "user"]
RateScope = Literal["user", "channel", "guild"]
Period = Literal["daily", "monthly"]

# `quotas` 資料表的 key
DAILY_TURNS = "daily_turns"
"""每人每日回合數：`global` 或 `user`。"""
DAILY_BUDGET = "daily_budget_usd"
"""每日預算：`global` 或 `guild`。"""
MONTHLY_BUDGET = "monthly_budget_usd"
"""每月預算：`global` 或 `guild`。"""
RATE_KEYS: dict[RateScope, str] = {
    "user": "user_rate_per_minute",
    "channel": "channel_rate_per_minute",
    "guild": "guild_rate_per_minute",
}
"""每分鐘請求數：`global`，或對應的 `user` / `channel` / `guild`。"""

_RATE_WHO = {"user": "你", "channel": "這個頻道", "guild": "這個伺服器"}
_BUDGET_REPLY = {
    ("global", "daily"): "今天的服務額度已經用完，台灣時間午夜後會恢復。",
    ("global", "monthly"): "這個月的服務額度已經用完，下個月 1 日會恢復。",
    ("guild", "daily"): "這個伺服器今天的額度已經用完，台灣時間午夜後會恢復。",
    ("guild", "monthly"): "這個伺服器這個月的額度已經用完，下個月 1 日會恢復。",
}


@dataclass(frozen=True, slots=True)
class BudgetAlert:
    """預算用到 80%（05 §4 模式 A）。"""

    scope: Literal["global", "guild"]
    scope_id: int
    period: Period
    spent_usd: float
    budget_usd: float


def _log_alert(alert: BudgetAlert) -> None:
    log.warning(
        "budget_warning",
        scope=alert.scope,
        scope_id=alert.scope_id,
        period=alert.period,
        spent_usd=round(alert.spent_usd, 4),
        budget_usd=alert.budget_usd,
    )


class TrialQuota:
    def __init__(
        self,
        repo: UsageRepo,
        overrides: QuotaRepo,
        *,
        daily_turns_per_user: int,
        daily_budget_usd: float,
        monthly_budget_usd: float,
        rate_per_minute: Mapping[RateScope, int],
        on_budget_warning: Callable[[BudgetAlert], None] = _log_alert,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """`on_budget_warning` 不能拋例外，要做的事（例如私訊 Owner）自己排成背景工作。"""
        self._repo = repo
        self._overrides = overrides
        self._defaults: dict[str, float] = {
            DAILY_TURNS: daily_turns_per_user,
            DAILY_BUDGET: daily_budget_usd,
            MONTHLY_BUDGET: monthly_budget_usd,
            **{RATE_KEYS[scope]: limit for scope, limit in rate_per_minute.items()},
        }
        self._on_warning = on_budget_warning
        self._clock = clock
        self._monotonic = monotonic
        self._hits: dict[tuple[str, int], deque[float]] = {}
        self._warned: set[tuple[str, int, str, datetime]] = set()

    def _today(self) -> datetime:
        local = self._clock().astimezone(TAIPEI)
        return local.replace(hour=0, minute=0, second=0, microsecond=0)

    async def _limits(self, targets: list[tuple[str, int]]) -> dict[tuple[str, int, str], float]:
        return await self._overrides.values(list(self._defaults), [("global", 0), *targets])

    def _limit(
        self, values: Mapping[tuple[str, int, str], float], key: str, scope: str, scope_id: int
    ) -> float:
        """這個對象自己的覆寫 → 全域覆寫 → 預設。"""
        found = values.get((scope, scope_id, key), values.get(("global", 0, key)))
        return self._defaults[key] if found is None else found

    async def turns_today(self, user_id: int) -> tuple[int, int]:
        """`(今天用了幾個回合, 每日上限)`，台灣時間午夜重新計算（`/模型` 顯示用）。"""
        values = await self._limits([("user", user_id)])
        limit = int(self._limit(values, DAILY_TURNS, "user", user_id))
        return await self._repo.turns_since(user_id, self._today()), limit

    async def check(self, user_id: int, guild_id: int | None, channel_id: int) -> str | None:
        """可以開始新回合就回傳 None，否則回傳給使用者看的原因（11 §5）。"""
        day = self._today()
        month = day.replace(day=1)
        rate_targets: list[tuple[RateScope, int]] = [("user", user_id), ("channel", channel_id)]
        if guild_id is not None:
            rate_targets.append(("guild", guild_id))
        values = await self._limits(list(rate_targets))

        turns = await self._repo.turns_since(user_id, day)
        daily_turns = int(self._limit(values, DAILY_TURNS, "user", user_id))
        if turns >= daily_turns:
            return (
                f"你今天已經問了 {turns} 次，達到每日上限 {daily_turns} 次。"
                "台灣時間午夜後會重新計算。"
            )
        budgets: list[tuple[Literal["global", "guild"], int]] = [("global", 0)]
        if guild_id is not None:
            budgets.append(("guild", guild_id))
        periods: list[tuple[Period, datetime, str]] = [
            ("daily", day, DAILY_BUDGET),
            ("monthly", month, MONTHLY_BUDGET),
        ]
        for scope, scope_id in budgets:
            for period, since, key in periods:
                # 伺服器預算沒有預設：沒設定就不限
                budget = (
                    self._limit(values, key, "global", 0)
                    if scope == "global"
                    else values.get((scope, scope_id, key))
                )
                if budget is not None and await self._over_budget(
                    scope, scope_id, period, since, budget
                ):
                    return _BUDGET_REPLY[scope, period]
        return self._rate_limited(values, rate_targets)

    async def _over_budget(
        self,
        scope: Literal["global", "guild"],
        scope_id: int,
        period: Period,
        since: datetime,
        budget: float,
    ) -> bool:
        spent = await self._repo.cost_since(since, guild_id=scope_id if scope == "guild" else None)
        if spent >= budget:
            log.warning(
                "budget_exhausted",
                scope=scope,
                scope_id=scope_id,
                period=period,
                spent_usd=round(spent, 4),
                budget_usd=budget,
            )
            return True
        mark = (scope, scope_id, period, since)
        if spent >= budget * WARN_RATIO and mark not in self._warned:
            self._warned.add(mark)
            self._on_warning(BudgetAlert(scope, scope_id, period, spent, budget))
        return False

    def _rate_limited(
        self, values: Mapping[tuple[str, int, str], float], targets: list[tuple[RateScope, int]]
    ) -> str | None:
        """任何一個對象在最近 60 秒內已經滿了就拒絕；放行時每個對象都記一次。"""
        now = self._monotonic()
        windows = []
        for scope, target_id in targets:
            hits = self._hits.setdefault((scope, target_id), deque())
            while hits and hits[0] <= now - RATE_WINDOW_S:
                hits.popleft()
            if len(hits) >= self._limit(values, RATE_KEYS[scope], scope, target_id):
                wait = max(1, round(hits[0] + RATE_WINDOW_S - now))
                return f"{_RATE_WHO[scope]}的請求太頻繁了，請 {wait} 秒後再試。"
            windows.append(hits)
        for hits in windows:
            hits.append(now)
        return None

    async def set(
        self,
        scope: QuotaScope,
        scope_id: int,
        key: str,
        value: float | None,
        *,
        actor_id: int,
        reason: str | None,
    ) -> None:
        """設定配額的覆寫（`/admin`「功能與配額」頁，#132）；None 是刪除、改回預設。

        `global` 的 `scope_id` 用 0。和稽核日誌在同一個交易裡；值沒有改變時不寫。
        """
        change = Change(actor_id, "quota.set", f"{scope}:{scope_id}:{key}", reason)
        await self._overrides.set(scope, scope_id, key, value, change=change, now=self._clock())
