"""Token → 金額換算與用量記錄（05 §4、§7）。

價格（每百萬 token、USD）來自模型目錄（`models` 表），由 Router 隨每次呼叫傳入（#89）；
建構時給的價格只在沒有目錄時使用。預設不分時段；只有 DeepSeek 官方端點有離峰價
（供應商的 `price_schedule: deepseek`，用 `is_deepseek_peak`）。

DeepSeek 官方（價格頁，2026-12-06 查證）：
- 尖峰：UTC 週一到週五 01:00–04:00、06:00–10:00；其他時間是離峰，價格是尖峰的一半。
- 不含中國國定假日（假日全天離峰）。假日無法判斷，一律照尖峰計，成本會略為高估。
- output 已包含思考 token（OpenAI 的慣例：reasoning_tokens 是 completion_tokens 的一部分）。
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog

from shield_ai.providers.base import Usage
from shield_ai.storage.usage import UsageRecord, UsageRepo

log = structlog.get_logger(__name__)

_PEAK_HOURS_UTC = frozenset({1, 2, 3, 6, 7, 8, 9})
OFFPEAK_RATIO = 0.5


@dataclass(frozen=True, slots=True)
class Price:
    """每百萬 token 的價格（USD）；有分時段時是尖峰價。"""

    input: float
    cache_hit: float
    output: float


def always_peak(at: datetime) -> bool:
    """不分時段的供應商：永遠照填的價格計算。"""
    return True


def is_deepseek_peak(at: datetime) -> bool:
    utc = at.astimezone(UTC)
    return utc.weekday() < 5 and utc.hour in _PEAK_HOURS_UTC


def cost_usd(usage: Usage, price: Price, *, peak: bool) -> float:
    missed = max(usage.input_tokens - usage.cached_tokens, 0)
    total = (
        missed * price.input
        + usage.cached_tokens * price.cache_hit
        + usage.output_tokens * price.output
    ) / 1_000_000
    return total if peak else total * OFFPEAK_RATIO


class UsageRecorder:
    """每次呼叫模型寫一筆 `usage_events`。"""

    def __init__(
        self,
        repo: UsageRepo,
        *,
        price: Price,
        is_peak: Callable[[datetime], bool] = always_peak,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._price = price
        self._is_peak = is_peak
        self._clock = clock

    async def record(
        self,
        *,
        user_id: int,
        guild_id: int | None,
        session_id: str,
        model: str,
        usage: Usage,
        price: Price | None = None,
        is_peak: Callable[[datetime], bool] | None = None,
        purpose: str = "chat",
        points: int | None = None,
    ) -> None:
        """`price` / `is_peak` 是這次呼叫的模型的價格；沒給時用建構時的設定。

        `purpose` 是呼叫的用途：回答是 `chat`，記憶的自動擷取是 `memory`，監看的判斷是 `watch`。
        `points` 是正式計費扣的點數（單位 0.1 點）。
        """
        now = self._clock()
        price = price or self._price
        is_peak = is_peak or self._is_peak
        record = UsageRecord(
            user_id=user_id,
            guild_id=guild_id,
            session_id=session_id,
            model=model,
            purpose=purpose,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            cost_usd=cost_usd(usage, price, peak=is_peak(now)),
            created_at=now,
            points=points,
        )
        try:
            await self._repo.add(record)
        except Exception as exc:
            # 記錄失敗（例如磁碟滿）不影響回答；這筆用量會漏記，日誌留下 token 數方便事後補。
            log.warning(
                "usage_record_failed",
                error=type(exc).__name__,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
            )
