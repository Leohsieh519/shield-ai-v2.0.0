import asyncio
import gc
from collections import Counter
from collections.abc import AsyncIterator

import pytest
from structlog.testing import capture_logs

from shield_ai.providers import keypool
from shield_ai.providers.base import ChatChunk, ChatRequest, Message, ProviderError
from shield_ai.providers.keypool import (
    LIMITED_S,
    MAX_WAIT_S,
    REVIEW_COOLDOWN_S,
    KeyPool,
    PooledImageProvider,
    PooledProvider,
)

KEYS = ["sk-aaaa1111", "sk-bbbb2222", "sk-cccc3333"]
REQUEST = ChatRequest(model="m", messages=(Message("user", "hi"),))


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_rotates_keys() -> None:
    pool = KeyPool(KEYS)
    assert [pool.acquire() for _ in range(4)] == [*KEYS, KEYS[0]]


def test_from_env_splits_and_dedupes() -> None:
    env = {"KEYS": " sk-a , sk-b,,sk-a "}
    assert len(KeyPool.from_env("KEYS", environ=env)) == 2
    assert len(KeyPool.from_env("MISSING", environ=env)) == 0
    assert KeyPool.from_env(None, environ=env).acquire() is None


def test_429_cools_down_then_comes_back() -> None:
    clock = Clock()
    pool = KeyPool(KEYS[:2], cooldown_s=60, clock=clock)
    pool.report(KEYS[0], 429)
    assert [pool.acquire() for _ in range(3)] == [KEYS[1]] * 3
    pool.report(KEYS[1], 429)
    assert pool.acquire() is None
    clock.now += 61
    assert {pool.acquire(), pool.acquire()} == set(KEYS[:2])


def test_401_disables_key() -> None:
    pool = KeyPool(KEYS[:2])
    pool.report(KEYS[0], 401)
    assert [pool.acquire() for _ in range(3)] == [KEYS[1]] * 3
    pool.report(KEYS[0], 500)  # 其他錯誤不影響金鑰
    pool.report(KEYS[1], 401)
    assert pool.acquire() is None


def test_402_cools_down_then_comes_back() -> None:
    clock = Clock()
    pool = KeyPool(KEYS[:1], cooldown_s=60, clock=clock)
    pool.report(KEYS[0], 402)
    assert pool.acquire() is None
    clock.now += 61  # 儲值後不用重啟就能再用
    assert pool.acquire() == KEYS[0]


def test_logs_only_last_four() -> None:
    pool = KeyPool(KEYS, name="deepseek")
    with capture_logs() as logs:
        pool.report(KEYS[0], 429)
        pool.report(KEYS[1], 401)
    assert [e["last4"] for e in logs] == ["…1111", "…2222"]
    assert all(k not in str(logs) for k in KEYS)
    assert all(k not in repr(pool) for k in KEYS)


class KeyedProvider:
    """依金鑰決定結果：`errors[key]` 有值就在第 `after` 個 chunk 之後丟出。"""

    def __init__(self, key: str, errors: dict[str, int], after: int = 0) -> None:
        self.key = key
        self.errors = errors
        self.after = after
        self.calls = 0

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self.calls += 1
        for i in range(2):
            if i == self.after and self.key in self.errors:
                status = self.errors[self.key]
                raise ProviderError("x", status=status, retryable=status != 401)
            yield ChatChunk(text_delta=self.key)


def pooled(errors: dict[str, int], after: int = 0) -> tuple[PooledProvider, KeyPool]:
    pool = KeyPool(KEYS)
    return PooledProvider(pool, lambda key: KeyedProvider(key, errors, after)), pool


async def texts(provider: PooledProvider) -> list[str | None]:
    return [c.text_delta async for c in provider.stream(REQUEST)]


async def test_retries_next_key_on_429_and_401() -> None:
    provider, pool = pooled({KEYS[0]: 429, KEYS[1]: 401})
    assert await texts(provider) == [KEYS[2], KEYS[2]]
    # 第一把冷卻中、第二把停用：之後都用第三把
    assert [pool.acquire() for _ in range(2)] == [KEYS[2], KEYS[2]]


async def test_retries_next_key_when_balance_is_empty() -> None:
    provider, _ = pooled({KEYS[0]: 402})
    assert await texts(provider) == [KEYS[1], KEYS[1]]


async def test_other_errors_are_not_retried() -> None:
    provider, _ = pooled({KEYS[0]: 500})
    with pytest.raises(ProviderError) as exc:
        await texts(provider)
    assert exc.value.status == 500


async def test_no_retry_after_streaming_started() -> None:
    # 已經送出內容再換金鑰重試，使用者會看到重複的文字
    provider, pool = pooled({KEYS[0]: 429}, after=1)
    with pytest.raises(ProviderError) as exc:
        await texts(provider)
    assert exc.value.status == 429
    assert pool.acquire() == KEYS[1]  # 這把還是進入冷卻


async def test_all_keys_exhausted_is_retryable() -> None:
    # 一直被限流：等到上限就放棄，不會無限重試（#581）
    clock = Clock()
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock.now += seconds

    errors = dict.fromkeys(KEYS, 429)
    pool = KeyPool(KEYS, clock=clock)
    provider = PooledProvider(pool, lambda key: KeyedProvider(key, errors), sleep=sleep)
    with pytest.raises(ProviderError) as exc:
        await texts(provider)
    assert exc.value.retryable  # Router 可以換備援模型
    assert sum(waits) == MAX_WAIT_S


async def test_slow_limited_keys_do_not_retry_forever() -> None:
    # 每次 429 都很慢時，輪完一圈前面的金鑰已經解除冷卻：不用等待，但也不能一直輪下去
    clock = Clock()
    tried: list[str] = []

    class Slow:
        def __init__(self, key: str) -> None:
            self.key = key

        async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
            tried.append(self.key)
            clock.now += 4
            raise ProviderError("x", status=429, retryable=True)
            yield

    with pytest.raises(ProviderError):
        await texts(PooledProvider(KeyPool(KEYS, clock=clock), Slow))
    assert len(tried) == 5


async def test_single_limited_key_waits_and_retries() -> None:
    # 只有一把金鑰時，一次 429 不能讓整個任務中斷（#581）
    clock = Clock()
    errors = {KEYS[0]: 429}
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock.now += seconds
        errors.clear()

    pool = KeyPool(KEYS[:1], clock=clock)
    provider = PooledProvider(pool, lambda key: KeyedProvider(key, errors), sleep=sleep)
    assert await texts(provider) == [KEYS[0], KEYS[0]]
    assert waits == [LIMITED_S]


async def test_retries_when_the_provider_takes_long_to_refuse() -> None:
    # Aither 會先等約 15 秒才拒絕：這段時間不能算進重試的上限（#617）
    clock = Clock()
    calls = 0

    async def sleep(seconds: float) -> None:
        clock.now += seconds

    class SlowRefusal:
        async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
            nonlocal calls
            calls += 1
            if calls == 1:
                clock.now += 15.5
                raise ProviderError("x", status=429, retryable=True)
            yield ChatChunk(text_delta="好")

    pool = KeyPool(KEYS[:1], clock=clock)
    provider = PooledProvider(pool, lambda key: SlowRefusal(), sleep=sleep)
    assert await texts(provider) == ["好"]


async def test_does_not_wait_when_out_of_balance() -> None:
    provider, _ = pooled(dict.fromkeys(KEYS, 402))
    with pytest.raises(ProviderError):
        await asyncio.wait_for(texts(provider), 1)


async def test_reuses_provider_per_key() -> None:
    made: list[str] = []

    def make(key: str) -> KeyedProvider:
        made.append(key)
        return KeyedProvider(key, {})

    provider = PooledProvider(KeyPool(KEYS[:1]), make)
    await texts(provider)
    await texts(provider)
    assert made == [KEYS[0]]


# ── 每把金鑰每分鐘限速（#116）──


def test_rpm_limits_each_key_per_minute() -> None:
    clock = Clock()
    pool = KeyPool(KEYS[:2], rpm=2, clock=clock)
    # 兩把輪流，各用滿 2 次後這一分鐘都拿不到
    assert [pool.acquire() for _ in range(4)] == [KEYS[0], KEYS[1], KEYS[0], KEYS[1]]
    assert pool.acquire() is None
    assert pool.wait_s() == 60.0
    clock.now += 30
    assert pool.acquire() is None and pool.wait_s() == 30.0
    clock.now += 30  # 第一次請求滑出時間窗
    assert pool.acquire() == KEYS[0]


def test_no_wait_when_a_slot_opens_after_acquire() -> None:
    # `take` 先 acquire 再算要等多久，名額或冷卻可能剛好在中間到期
    clock = Clock()
    pool = KeyPool(KEYS[:1], rpm=1, clock=clock)
    assert pool.acquire() == KEYS[0] and pool.acquire() is None
    clock.now += 60
    assert pool.wait_s() == 0.0
    pool.report(KEYS[0], 429)
    assert pool.acquire() is None
    clock.now += 60
    assert pool.wait_s() == 0.0 and pool.acquire() == KEYS[0]


def test_no_wait_when_keys_are_disabled() -> None:
    # 停用的金鑰等也沒用，交給 Router 換備援
    pool = KeyPool(KEYS[:1], rpm=40)
    pool.report(KEYS[0], 401)
    assert pool.acquire() is None and pool.wait_s() is None


async def test_waits_for_a_slot_instead_of_sending() -> None:
    clock = Clock()
    pool = KeyPool(KEYS[:1], rpm=1, clock=clock)
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock.now += seconds

    provider = PooledProvider(pool, lambda key: KeyedProvider(key, {}), sleep=sleep)
    assert await texts(provider) == [KEYS[0], KEYS[0]]
    clock.now += 50
    assert await texts(provider) == [KEYS[0], KEYS[0]]  # 等 10 秒名額空出來
    assert slept == [10.0]


async def test_gives_up_after_max_wait() -> None:
    clock = Clock()
    pool = KeyPool(KEYS[:1], rpm=1, clock=clock)

    async def sleep(seconds: float) -> None:  # pragma: no cover - 不該等
        raise AssertionError(seconds)

    provider = PooledProvider(pool, lambda key: KeyedProvider(key, {}), sleep=sleep)
    await texts(provider)
    with pytest.raises(ProviderError) as exc:  # 還要等 60 秒，超過上限
        await texts(provider)
    assert exc.value.retryable


def test_nim_vendor_is_limited_to_40_rpm() -> None:
    from shield_ai.providers.catalog import _key_rpm

    assert _key_rpm("nvidia-nim") == 40
    assert _key_rpm("deepseek") is None and _key_rpm("my-own") is None


# ── 審查用的金鑰（#575）──


async def test_review_cooldown_is_separate_and_short() -> None:
    clock = Clock()
    chat = KeyPool(KEYS[:1], clock=clock)
    review = chat.for_review()
    chat.report(KEYS[0], 429)
    assert chat.acquire() is None and review.acquire() == KEYS[0]
    review.report(KEYS[0], 429)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock.now += seconds

    assert await review.take(sleep=sleep) == KEYS[0] and waits == [REVIEW_COOLDOWN_S]
    assert chat.acquire() is None  # 聊天的冷卻比較久，還沒結束


async def test_review_shares_disabled_keys_and_rpm() -> None:
    clock = Clock()
    chat = KeyPool(KEYS[:2], rpm=1, clock=clock)
    review = chat.for_review()
    review.report(KEYS[0], 401)
    assert chat.acquire() == KEYS[1]  # 審查發現金鑰無效，聊天也不再用
    assert review.acquire() is None  # 聊天用掉了這一分鐘的名額


async def test_review_does_not_wait_when_out_of_balance() -> None:
    review = KeyPool(KEYS[:1], clock=Clock()).for_review()
    review.report(KEYS[0], 402)
    assert await review.take() is None


# ── 同時請求的上限（#617）──


class Gauge:
    """記錄每把金鑰同時進行幾個請求。"""

    def __init__(self) -> None:
        self.now: Counter[str] = Counter()
        self.peak: Counter[str] = Counter()
        self.done = 0

    async def work(self, key: str) -> None:
        self.now[key] += 1
        self.peak[key] = max(self.peak[key], self.now[key])
        await asyncio.sleep(0.005)
        self.now[key] -= 1
        self.done += 1

    def chat(self, key: str) -> "GaugedChat":
        return GaugedChat(self, key)


class GaugedChat:
    def __init__(self, gauge: Gauge, key: str) -> None:
        self.gauge, self.key = gauge, key

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        await self.gauge.work(self.key)
        yield ChatChunk(text_delta=self.key)

    async def generate(self, prompt: str, *, image: str | None = None) -> str:
        await self.gauge.work(self.key)
        return self.key


@pytest.mark.parametrize("keys", [1, 2])
async def test_every_kind_of_request_shares_the_limit(keys: int) -> None:
    # 聊天、生圖、審查全部同時送：每把金鑰都不超過 3 個，也全部做得完；多一把金鑰就多 3 個
    gauge = Gauge()
    pool = KeyPool(KEYS[:keys], parallel=3)
    review = pool.for_review()
    images = PooledImageProvider(pool, gauge.chat)

    async def moderate() -> None:
        key = await review.take()
        assert key is not None
        async with review.slot(key):
            await gauge.work(key)

    await asyncio.gather(
        *(texts(PooledProvider(pool, gauge.chat)) for _ in range(10)),
        *(images.generate("貓") for _ in range(10)),
        *(moderate() for _ in range(10)),
    )
    assert gauge.peak == dict.fromkeys(KEYS[:keys], 3) and gauge.done == 30


async def test_queue_is_first_come_first_served() -> None:
    pool = KeyPool(KEYS[:1], parallel=1)
    order: list[int] = []

    async def ask(n: int) -> None:
        async with pool.slot(KEYS[0]):
            order.append(n)
            await asyncio.sleep(0)

    await asyncio.gather(*(ask(n) for n in range(5)))
    assert order == [0, 1, 2, 3, 4]


async def test_picks_the_least_busy_key() -> None:
    pool = KeyPool(KEYS[:2], parallel=3)
    async with pool.slot(KEYS[0]):
        assert [pool.acquire() for _ in range(3)] == [KEYS[1]] * 3
    assert {pool.acquire(), pool.acquire()} == set(KEYS[:2])  # 一樣空時輪流


async def test_slot_is_released_after_failure_stop_or_cancel() -> None:
    pool = KeyPool(KEYS[:1], parallel=1)
    broken = PooledProvider(pool, lambda key: KeyedProvider(key, {key: 500}))
    with pytest.raises(ProviderError):
        await texts(broken)

    fine = PooledProvider(pool, lambda key: KeyedProvider(key, {}))
    async for _ in fine.stream(REQUEST):  # 使用者按了停止：讀到一半就不讀了
        break
    gc.collect()

    async with pool.slot(KEYS[0]):
        waiting = asyncio.create_task(texts(fine))
        await asyncio.sleep(0)
        waiting.cancel()  # 排隊中被取消
        await asyncio.gather(waiting, return_exceptions=True)
    assert await asyncio.wait_for(texts(fine), 1) == [KEYS[0], KEYS[0]]
    assert pool._lines[KEYS[0]] == []


def test_aither_vendor_is_limited_to_three_at_once() -> None:
    from shield_ai.providers.catalog import _key_parallel

    assert _key_parallel("aither") == 3
    assert _key_parallel("deepseek") is None and _key_parallel("my-own") is None


async def test_waiting_request_reports_its_place(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keypool, "QUEUE_TICK_S", 0.01)
    pool = KeyPool(KEYS[:1], parallel=1)
    provider = PooledProvider(pool, lambda key: KeyedProvider(key, {}))
    with pool.ticket(KEYS[0]):
        ahead = pool.ticket(KEYS[0])
        with ahead:
            stream = provider.stream(REQUEST)
            assert [(await anext(stream)).queued for _ in range(2)] == [2, 2]
        assert (await anext(stream)).queued == 1  # 前面的人不等了
    rest = [c async for c in stream]
    assert rest[0].queued == 0 and [c.text_delta for c in rest[1:]] == [KEYS[0], KEYS[0]]
    # 不用排隊時不多送任何東西
    assert all([c.queued is None async for c in provider.stream(REQUEST)])
