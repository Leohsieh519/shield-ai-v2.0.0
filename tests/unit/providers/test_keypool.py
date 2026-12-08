from collections.abc import AsyncIterator

import pytest
from structlog.testing import capture_logs

from shield_ai.providers.base import ChatChunk, ChatRequest, Message, ProviderError
from shield_ai.providers.keypool import KeyPool, PooledProvider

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
    provider, _ = pooled(dict.fromkeys(KEYS, 429))
    with pytest.raises(ProviderError) as exc:
        await texts(provider)
    assert exc.value.retryable  # Router 可以換備援模型


async def test_reuses_provider_per_key() -> None:
    made: list[str] = []

    def make(key: str) -> KeyedProvider:
        made.append(key)
        return KeyedProvider(key, {})

    provider = PooledProvider(KeyPool(KEYS[:1]), make)
    await texts(provider)
    await texts(provider)
    assert made == [KEYS[0]]
