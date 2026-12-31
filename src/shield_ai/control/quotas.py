"""總量上限：預算與速率限制（05 §4 模式 A、02 §3.4），以及工具扣幾點。

- 沒有每個人每天能問幾次的上限（#464）：試用期不限，正式計費由點數限制。
- 全域與伺服器的每日 / 每月預算（USD）、速率限制（請求數 / 分鐘，
  使用者 / 頻道 / 伺服器）。「一天」「一個月」以台灣時間計算。
- 預設值在 `config/default.yaml`；執行期的覆寫存在 `quotas` 資料表（#131）：
  `global` 那一列改所有人的預設，`user` / `channel` / `guild` 那一列只改那一個對象。
  伺服器預算沒有預設（不限），要設定了才有。
- 回合開始前檢查；超過就不呼叫模型。
- 預算達 80% 時呼叫 `on_budget_warning`（每個預算每個期間一次；私訊 Developer 之後做，
  目前記 warning）；達 100% 停止服務（降級到 `fast` 要等 Router）。
- 速率限制只放記憶體（01 §8：單一行程），重啟後重新計算。
- 工具沒有次數上限（#584）。要花外部服務費用的（搜尋、生圖）在正式計費時另外扣點，每次扣幾點
  也存在 `quotas`（只有全域）。工具每次執行寫一筆 `usage_events`（`purpose='tool'`、`model`
  是工具名稱、token 與費用都是 0，不影響預算）。
- 提醒與排程的個數、每天自動執行幾次、監看的最短間隔也存在 `quotas`（全域或個別使用者，#586），
  由 `scheduler` 檢查。
- 速率限制設成 0 = 不限制（`NO_LIMIT`）；預算不適用（預算 0 = 停止服務）。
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
from shield_ai.storage.usage import UsageRecord, UsageRepo

log = structlog.get_logger(__name__)

TAIPEI = timezone(timedelta(hours=8))
WARN_RATIO = 0.8
RATE_WINDOW_S = 60.0

QuotaScope = Literal["global", "guild", "channel", "user"]
RateScope = Literal["user", "channel", "guild"]
Period = Literal["daily", "monthly"]

# `quotas` 資料表的 key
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
SEARCH_POINTS = "tool_points_search"
IMAGE_POINTS = "tool_points_image"
TOOL_POINTS = {
    "web_search": SEARCH_POINTS,
    "image_gen": IMAGE_POINTS,
    "image_edit": IMAGE_POINTS,
}
"""正式計費時另外扣點的工具 → 每次扣幾點的 key（只有 `global`，0 = 不扣，#584）。"""
MAX_REMINDERS = "proactive_max_reminders"
MAX_SCHEDULES = "proactive_max_schedules"
DAILY_RUNS = "proactive_daily_runs"
"""每人最多幾個提醒、幾個排程、每天自動執行幾次排程（F15、#586）：`global` 或 `user`。
試用期也適用：自動執行沒有人在看，不能只靠全站預算擋。"""
WATCH_MINUTES = "proactive_watch_minutes"
"""監看最短幾分鐘一次（F15）：`global` 或 `user`，沒有「不限制」。"""
NO_LIMIT = 0
"""速率限制與提醒、排程的上限設成 0 = 不限制。
要禁止使用改用維護模式或功能旗標（02 §2、§3.5）；預算不適用，預算 0 就是停止服務。"""
TOOL_PURPOSE = "tool"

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
        daily_budget_usd: float,
        monthly_budget_usd: float,
        rate_per_minute: Mapping[RateScope, int],
        tool_points: Mapping[str, float],
        task_limits: Mapping[str, float],
        on_budget_warning: Callable[[BudgetAlert], None] = _log_alert,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """`tool_points` 是 `SEARCH_POINTS`、`IMAGE_POINTS` 的預設；
        `task_limits` 是 `MAX_REMINDERS`、`MAX_SCHEDULES`、`DAILY_RUNS`、`WATCH_MINUTES` 的預設。

        `on_budget_warning` 不能拋例外，要做的事（例如私訊 Developer）自己排成背景工作。"""
        self._repo = repo
        self._overrides = overrides
        self._defaults: dict[str, float] = {
            DAILY_BUDGET: daily_budget_usd,
            MONTHLY_BUDGET: monthly_budget_usd,
            **{RATE_KEYS[scope]: limit for scope, limit in rate_per_minute.items()},
            **tool_points,
            **task_limits,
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

    async def global_spend(self) -> dict[Period, tuple[float, float]]:
        """全域今天、這個月的 `(花費, 預算)`，USD、台灣時間（`/admin` 總覽顯示用）。"""
        day = self._today()
        values = await self._limits([])
        return {
            "daily": (
                await self._repo.cost_since(day),
                self._limit(values, DAILY_BUDGET, "global", 0),
            ),
            "monthly": (
                await self._repo.cost_since(day.replace(day=1)),
                self._limit(values, MONTHLY_BUDGET, "global", 0),
            ),
        }

    async def check(self, user_id: int, guild_id: int | None, channel_id: int) -> str | None:
        """可以開始新回合就回傳 None，否則回傳給使用者看的原因（11 §5）。"""
        day = self._today()
        month = day.replace(day=1)
        rate_targets: list[tuple[RateScope, int]] = [("user", user_id), ("channel", channel_id)]
        if guild_id is not None:
            rate_targets.append(("guild", guild_id))
        values = await self._limits(list(rate_targets))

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
        """任何一個對象在最近 60 秒內已經滿了就拒絕；放行時每個有上限的對象都記一次。"""
        now = self._monotonic()
        windows = []
        for scope, target_id in targets:
            limit = self._limit(values, RATE_KEYS[scope], scope, target_id)
            if limit == NO_LIMIT:
                continue
            hits = self._hits.setdefault((scope, target_id), deque())
            while hits and hits[0] <= now - RATE_WINDOW_S:
                hits.popleft()
            if len(hits) >= limit:
                wait = max(1, round(hits[0] + RATE_WINDOW_S - now))
                return f"{_RATE_WHO[scope]}的請求太頻繁了，請 {wait} 秒後再試。"
            windows.append(hits)
        for hits in windows:
            hits.append(now)
        return None

    async def budget_left(self) -> bool:
        """全站今天與這個月的預算都還有剩（背景工作呼叫模型前檢查，不算請求數）。"""
        return all(spent < budget for spent, budget in (await self.global_spend()).values())

    async def task_limit(self, user_id: int, key: str) -> int:
        """`MAX_REMINDERS`、`MAX_SCHEDULES`、`DAILY_RUNS` 對這個人的上限，0 = 不限制；
        `WATCH_MINUTES` 是最短幾分鐘。"""
        values = await self._limits([("user", user_id)])
        return int(self._limit(values, key, "user", user_id))

    async def tool_points(self) -> dict[str, float]:
        """另外扣點的工具目前每次扣幾點（還沒套用試用活動的折扣）。"""
        values = await self._limits([])
        return {name: self._limit(values, key, "global", 0) for name, key in TOOL_POINTS.items()}

    async def record_tool(
        self, user_id: int, guild_id: int | None, session_id: str, tool: str, points: int | None
    ) -> None:
        """工具執行前記一筆，`points` 是扣的點數（0.1 點）；寫入失敗只記 warning，這次會漏記。"""
        record = UsageRecord(
            user_id,
            guild_id,
            session_id,
            tool,
            TOOL_PURPOSE,
            0,
            0,
            0,
            0,
            0.0,
            self._clock(),
            points=points,
        )
        try:
            await self._repo.add(record)
        except Exception as exc:
            log.warning("tool_use_record_failed", tool=tool, error=type(exc).__name__)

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
        """設定配額的覆寫（`/admin` 的「方案與額度」「使用者與伺服器」頁）；None 是刪除、改回預設。

        `global` 的 `scope_id` 用 0。和稽核日誌在同一個交易裡；值沒有改變時不寫。
        """
        change = Change(actor_id, "quota.set", f"{scope}:{scope_id}:{key}", reason)
        await self._overrides.set(scope, scope_id, key, value, change=change, now=self._clock())
