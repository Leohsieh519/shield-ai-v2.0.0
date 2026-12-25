"""選模型、備援、熔斷（05 §5、#65）。

順序：使用者偏好（模型啟用且沒有熔斷）→ `default` 角色的主要模型 → 備援。
429 / 5xx / 逾時（可重試）、402（餘額不足）、404（模型下架）→ 換下一個模型；
400 / 401 / 內容被拒 → 不重試。
換金鑰在更下層（`PooledProvider`）。**已經收到內容就不換模型**：串流到一半才失敗，
換模型重來會讓使用者看到兩份不同的開頭。

每次嘗試的結果與延遲（到第一個 chunk）寫進 `ModelStats`，給 `/admin` 總覽（#139）。
"""

import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

import structlog

from shield_ai.observability.cost import Price, always_peak, is_deepseek_peak
from shield_ai.observability.status import ModelStats
from shield_ai.providers.base import (
    ChatChunk,
    ChatProvider,
    ChatRequest,
    Effort,
    NoModelAvailable,
    ProviderError,
)
from shield_ai.providers.catalog import Catalog, UnknownAdapter

log = structlog.get_logger(__name__)

WINDOW_S = 60.0
OPEN_S = 120.0
_MODEL_UNAVAILABLE = (402, 404)
"""供應商餘額不足、模型不存在（下架、改名）：重試同一個模型沒用，但備援模型可以回答。"""
MIN_CALLS = 3
"""視窗內至少要有這麼多次呼叫才判斷錯誤率，避免一次偶發錯誤就熔斷。"""


@dataclass(frozen=True, slots=True)
class Choice:
    """一個可以呼叫的模型。"""

    key: str
    """熔斷用的識別（目錄的 `models.id`，或固定模型的 ID）。"""
    model_id: str
    """送給供應商的模型 ID。"""
    name: str
    """顯示名稱（回答卡 footer），`供應商/模型`。"""
    provider: ChatProvider
    price: Price | None = None
    """`None` 時用 `UsageRecorder` 的預設價格。"""
    is_peak: Callable[[datetime], bool] = always_peak
    vision: bool = False
    """模型能不能直接看圖（目錄的能力 `vision`，#127）。"""
    reasoning: str = "none"
    """思考模式（能力 `reasoning`，05 §1）：`none` 不能設定、`always` 不能關、`toggle` 都可以。"""
    multiplier: float = 1.0
    """正式計費的點數倍率（05 §4）。"""
    min_tier: str | None = None
    """正式計費時可以使用的最低等級；None 是不限。"""
    vendor: str = ""
    """供應商名稱；排隊時只建議換別家的模型（#617）。"""
    busy: Callable[[], bool] = lambda: False
    """現在送請求要不要排隊。"""


def effort_for(choice: Choice, requested: Effort | None) -> Effort | None:
    """實際送給這個模型的思考強度（#115）。

    `none` 能力的模型不送；`always` 的模型關不掉，使用者選「關」時送最低的 `low`。
    """
    if requested is None or choice.reasoning not in ("always", "toggle"):
        return None
    if requested == "none" and choice.reasoning == "always":
        return "low"
    return requested


class CircuitBreaker:
    """某模型 1 分鐘內錯誤率 > 50% → 暫停 2 分鐘（只存記憶體）。"""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._calls: dict[str, deque[tuple[float, bool]]] = {}
        self._open_until: dict[str, float] = {}

    def is_open(self, key: str) -> bool:
        return self._open_until.get(key, 0.0) > self._clock()

    def record(self, key: str, *, ok: bool) -> None:
        now = self._clock()
        calls = self._calls.setdefault(key, deque())
        calls.append((now, ok))
        while calls and calls[0][0] < now - WINDOW_S:
            calls.popleft()
        failed = sum(1 for _, good in calls if not good)
        if len(calls) >= MIN_CALLS and failed * 2 > len(calls):
            self._open_until[key] = now + OPEN_S
            calls.clear()
            log.warning("模型錯誤率過高，暫停使用", model=key, seconds=OPEN_S)


Source = Callable[[int], Awaitable[Sequence[Choice]]]
"""使用者 id → 依序要試的模型。"""


class Router:
    def __init__(
        self,
        source: Source,
        *,
        breaker: CircuitBreaker | None = None,
        stats: ModelStats | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """`stats` 可以給多個 Router 共用（總覽看的是全部的呼叫）；`clock` 量延遲用。"""
        self._source = source
        self._breaker = breaker or CircuitBreaker()
        self._stats = stats or ModelStats()
        self._clock = clock

    @classmethod
    def fixed(cls, provider: ChatProvider, model: str, name: str) -> "Router":
        """只有一個模型（測試、或沒有目錄時）。"""
        choice = Choice(model, model, name, provider)

        async def source(user_id: int) -> Sequence[Choice]:
            return (choice,)

        return cls(source)

    async def choices(self, user_id: int) -> tuple[Choice, ...]:
        """這位使用者依序要用的模型；第一個是原本的選擇（footer 的「原選擇」）。"""
        return tuple(await self._source(user_id))

    async def stream(
        self,
        choices: Sequence[Choice],
        request: ChatRequest,
        *,
        blind: Callable[[ChatRequest], Awaitable[ChatRequest]] | None = None,
    ) -> AsyncIterator[tuple[Choice, ChatChunk]]:
        """依序嘗試，吐出 `(實際使用的模型, chunk)`。`request.model` 會換成各模型的 ID。

        請求帶圖片、但這個模型沒有 vision 時改送 `blind(request)`（圖片換成文字描述，#127）。
        """
        if not choices:
            raise NoModelAvailable
        # 熔斷中的先跳過；全部都在熔斷中時照樣全部嘗試（總比直接失敗好）
        healthy = [c for c in choices if not self._breaker.is_open(c.key)] or list(choices)
        error: ProviderError | None = None
        for choice in healthy:
            started = False
            begin = self._clock()
            latency: float | None = None
            sent = request
            if blind is not None and not choice.vision and any(m.images for m in request.messages):
                sent = await blind(request)
            try:
                params = replace(
                    sent.params,
                    reasoning_effort=effort_for(choice, sent.params.reasoning_effort),
                )
                async for chunk in choice.provider.stream(
                    replace(sent, model=choice.model_id, params=params)
                ):
                    if chunk.queued is not None:
                        begin = self._clock()  # 排隊不算模型的延遲，之後失敗也還能換備援
                        yield choice, chunk
                        continue
                    if latency is None:
                        latency = self._clock() - begin
                    started = True
                    yield choice, chunk
            except ProviderError as exc:
                self._stats.record(choice.key, choice.name, ok=False)
                fallback = exc.retryable or exc.status in _MODEL_UNAVAILABLE
                if fallback:
                    # 400 / 401 是請求或設定的問題，不算模型不健康
                    self._breaker.record(choice.key, ok=False)
                if started or not fallback:
                    raise
                log.warning("模型失敗，改用備援", model=choice.key, status=exc.status)
                error = exc
                continue
            self._breaker.record(choice.key, ok=True)
            self._stats.record(choice.key, choice.name, ok=True, latency_s=latency)
            return
        assert error is not None
        raise error


def _choice(catalog: Catalog, model_id: int) -> Choice | None:
    model = catalog.model(model_id)
    if model is None or not catalog.usable(model):
        return None
    provider = catalog.provider(model.provider_id)
    assert provider is not None
    try:
        chat = catalog.chat_provider(model)
    except UnknownAdapter:
        return None
    schedule = provider.extra.get("price_schedule")
    return Choice(
        key=str(model.id),
        model_id=model.model_id,
        name=catalog.label(model),
        provider=chat,
        price=Price(input=model.price_in, cache_hit=model.price_cache_hit, output=model.price_out),
        is_peak=is_deepseek_peak if schedule == "deepseek" else always_peak,
        vision=bool(model.capabilities.get("vision", False)),
        reasoning=str(model.capabilities.get("reasoning", "none")),
        multiplier=model.multiplier,
        min_tier=model.min_tier,
        vendor=provider.name,
        busy=catalog.key_pool(provider.id).busy,
    )


def chat_choices(catalog: Catalog) -> list[Choice]:
    """所有可以用的聊天模型（點數用完時從這裡挑倍率最低的，05 §4）。"""
    return [c for m in catalog.chat_models() if (c := _choice(catalog, m.id)) is not None]


BACKGROUND = "fast"
"""背景工作（記憶擷取、摘要、研究子 Agent）的角色；沒有設定時跟著聊天模型（#464）。"""


def _role_choices(catalog: Catalog, role: str) -> tuple[Choice, ...]:
    found = tuple(c for m in catalog.role(role) if (c := _choice(catalog, m.id)) is not None)
    return _role_choices(catalog, "default") if role == BACKGROUND and not found else found


def vision_source(catalog: Catalog) -> Source:
    """回答的模型不能看圖時，用聊天模型裡第一個能看圖的來描述圖片（#127、#464）。"""

    async def source(user_id: int) -> Sequence[Choice]:
        return tuple(c for c in _role_choices(catalog, "default") if c.vision)

    return source


def catalog_source(
    catalog: Catalog,
    *,
    preference: Callable[[int], Awaitable[int | None]] | None = None,
    role: str = "default",
) -> Source:
    """從目錄取模型：使用者偏好（`models.id`）排第一，接著是 `role` 角色（預設 `default`）。"""

    async def preferred(user_id: int) -> int | None:
        if preference is None:
            return None
        try:
            return await preference(user_id)
        except Exception as exc:
            # 讀不到偏好（例如 DB 被鎖住）就用預設模型，不要整個回答失敗
            log.warning("model_preference_failed", error=type(exc).__name__)
            return None

    async def source(user_id: int) -> Sequence[Choice]:
        choices = _role_choices(catalog, role)
        pick = await preferred(user_id)
        if pick is None or (first := _choice(catalog, pick)) is None:
            return choices
        return (first, *(c for c in choices if c.key != first.key))

    return source
