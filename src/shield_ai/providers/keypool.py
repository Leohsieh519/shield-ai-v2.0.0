"""一個供應商的多把金鑰：輪流使用，每分鐘限速、429 冷卻、401 停用（05 §2、#65、#116）。

有同時上限的供應商，所有請求先在這裡排隊（`slot`，#617）。

金鑰從 `key_ref` 指向的環境變數讀（逗號分隔多把），不進 DB。日誌只記末四碼。
401 時私訊 Developer 是 P2（#65 決定 4），P1 先記 error 日誌。
"""

import asyncio
import os
import re
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager, suppress

import structlog

from shield_ai.providers import balance
from shield_ai.providers.base import (
    ChatChunk,
    ChatProvider,
    ChatRequest,
    ImageProvider,
    ProviderError,
)
from shield_ai.providers.vendors import VENDORS

log = structlog.get_logger(__name__)

KEY_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*_API_KEYS?")
"""`key_ref` 可以指向的環境變數名稱：必須以 `_API_KEY` 或 `_API_KEYS` 結尾（#97 審查）。

目錄的金鑰會當成 `Authorization` 送到供應商的 `base_url`。限制名稱，避免打錯字或擁有者帳號
被盜時，把 `DISCORD_TOKEN`、`MASTER_KEY` 這類主機機密送到第三方。
"""

COOLDOWN_S = 60.0
"""402（餘額不足）之後這把金鑰暫停使用的秒數。"""

LIMITED_S = 5.0
"""429（限流）之後這把金鑰暫停使用的秒數；沒有別把可用時等它結束再試（#581）。"""

KEY_STATUSES = (401, 402, 429)
"""換一把金鑰就可能成功的狀態碼。"""

WINDOW_S = 60.0
"""`rpm` 計算的時間窗。"""

REVIEW_COOLDOWN_S = 2.0
"""審查碰到 429 後等幾秒再試一次（`KeyPool.for_review`，#575）。"""

QUEUE_TICK_S = 1.0
"""排隊時隔幾秒回報一次排第幾位（#617）；輪到時馬上繼續，不用等。"""

MAX_WAIT_S = 15.0
"""一次請求最多等多久（滿額，或第一次失敗之後）；再久就當成沒有金鑰，讓 Router 換備援
（#116、#581）。不含 `slot` 的排隊。"""


def last4(key: str) -> str:
    """日誌與介面只顯示末四碼。"""
    return "…" + key[-4:]


class KeyPool:
    def __init__(
        self,
        keys: Sequence[str],
        *,
        name: str = "",
        rpm: int | None = None,
        parallel: int | None = None,
        cooldown_s: float = COOLDOWN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._keys = list(dict.fromkeys(keys))
        self._name = name
        self._rpm = rpm
        """每把金鑰每分鐘的請求上限；None 是不限（#116）。"""
        self._parallel = parallel
        """每把金鑰同時請求的上限；None 是不限（#617）。"""
        self._lines: defaultdict[str, list[asyncio.Event]] = defaultdict(list)
        """每把金鑰的隊伍：最前面 `parallel` 個正在進行，後面的在排隊。"""
        self._cooldown_s = cooldown_s
        self._clock = clock
        self._next = 0
        self._cooling_until: dict[str, float] = {}
        self._disabled: set[str] = set()
        self._sent: dict[str, deque[float]] = {}
        self._limited_s = LIMITED_S

    @classmethod
    def from_env(
        cls,
        key_ref: str | None,
        *,
        environ: Mapping[str, str] = os.environ,
        name: str = "",
        extra: Sequence[str] = (),
        rpm: int | None = None,
        parallel: int | None = None,
    ) -> "KeyPool":
        """環境變數裡逗號分隔的金鑰，再接上 `extra`（`/admin` 貼上的，#104）。"""
        raw = environ.get(key_ref, "") if key_ref else ""
        keys = [*(k.strip() for k in raw.split(",") if k.strip()), *extra]
        return cls(keys, name=name, rpm=rpm, parallel=parallel)

    def for_review(self) -> "KeyPool":
        """審查用的同一組金鑰：冷卻分開算，429 只等 `REVIEW_COOLDOWN_S` 秒（#575）。

        審查全部失敗時 bot 會拒絕回答，不能因為聊天碰到 429 就跟著停。
        每分鐘的用量、401 停用與同時請求的名額是金鑰本身的狀態，照樣共用。
        """
        pool = KeyPool(
            self._keys,
            name=self._name,
            rpm=self._rpm,
            parallel=self._parallel,
            cooldown_s=self._cooldown_s,
            clock=self._clock,
        )
        pool._sent, pool._disabled = self._sent, self._disabled
        pool._limited_s = REVIEW_COOLDOWN_S
        pool.keep_queues(self)
        return pool

    def keep_queues(self, other: "KeyPool") -> None:
        """和 `other` 共用排隊：審查和聊天算在一起；換金鑰時，還沒結束的請求也照樣算。"""
        self._lines = other._lines

    @contextmanager
    def ticket(self, key: str) -> Iterator[AsyncIterator[int]]:
        """排進這把金鑰的隊伍，離開時讓出位置（先到先做，#617）。

        先讀完給的 iterator 才輪到：排隊時每 `QUEUE_TICK_S` 秒回報排第幾位，不用排就是空的。
        從送出請求到收完回應都要排著；排著時不能再等另一個名額，否則會互相卡住。
        """
        line = self._lines[key]
        ready = asyncio.Event()
        line.append(ready)
        self._admit(line)
        try:
            yield self._places(line, ready)
        finally:
            line.remove(ready)
            self._admit(line)

    def _admit(self, line: list[asyncio.Event]) -> None:
        for ready in line[: self._parallel]:
            ready.set()

    async def _places(self, line: list[asyncio.Event], ready: asyncio.Event) -> AsyncIterator[int]:
        if ready.is_set():
            return
        assert self._parallel is not None
        start = self._clock()
        while not ready.is_set():
            yield line.index(ready) - self._parallel + 1
            with suppress(TimeoutError):
                await asyncio.wait_for(ready.wait(), QUEUE_TICK_S)
        waited = round(self._clock() - start, 1)
        log.info("provider_queued", provider=self._name, waited_s=waited)

    @asynccontextmanager
    async def slot(self, key: str) -> AsyncIterator[None]:
        """等到輪到了才進去；不需要知道排第幾位時用。"""
        with self.ticket(key) as places:
            async for _ in places:
                pass
            yield

    def __repr__(self) -> str:
        # 不印出金鑰
        return f"KeyPool({self._name!r}, keys={len(self._keys)})"

    def __len__(self) -> int:
        return len(self._keys)

    async def balances(self, base_url: str) -> list[tuple[str, list[balance.Balance] | str]] | None:
        """只查名稱與網址都相符的內建廠商。包含冷卻中的金鑰，不影響輪替。"""
        vendor = next((v for v in VENDORS if v.name == self._name), None)
        if vendor is None or vendor.lookup is None or base_url.rstrip("/") != vendor.base_url:
            return None
        if not self._keys:
            return []
        return await balance.query(vendor.lookup, vendor.base_url, self._keys)

    def _recent(self, key: str, now: float) -> deque[float]:
        sent = self._sent.setdefault(key, deque())
        while sent and sent[0] <= now - WINDOW_S:
            sent.popleft()
        return sent

    def _ready(self, now: float) -> list[str]:
        """現在可以用的金鑰，從輪到的那一把開始排。"""
        return [
            key
            for key in (*self._keys[self._next :], *self._keys[: self._next])
            if key not in self._disabled
            and self._cooling_until.get(key, 0.0) <= now
            and (self._rpm is None or len(self._recent(key, now)) < self._rpm)
        ]

    def busy(self) -> bool:
        """現在送請求的話要等（或沒有金鑰能用）；排隊時挑別家模型用（#617）。"""
        ready = self._ready(self._clock())
        return not any(
            self._parallel is None or len(self._lines[key]) < self._parallel for key in ready
        )

    def acquire(self) -> str | None:
        """輪到的下一把可用金鑰；全部冷卻中、已停用或這一分鐘滿額時是 None。"""
        now = self._clock()
        if not (ready := self._ready(now)):
            return None
        # 選請求最少的；一樣多時照順序輪流
        key = min(ready, key=lambda k: len(self._lines[k]))
        if self._rpm is not None:
            self._recent(key, now).append(now)
        self._next = (self._keys.index(key) + 1) % len(self._keys)
        return key

    def wait_s(self) -> float | None:
        """`acquire` 拿不到時，最快幾秒後有金鑰的名額空出來。

        金鑰都已停用時是 None。`acquire` 之後名額（或冷卻）剛好到期、已經有空位時是 0。
        """
        now = self._clock()
        waits = []
        for key in self._keys:
            if key in self._disabled:
                continue
            if (cooling := self._cooling_until.get(key, 0.0) - now) > 0:
                waits.append(cooling)
                continue
            sent = self._recent(key, now)
            full = self._rpm is not None and len(sent) >= self._rpm
            waits.append(sent[0] + WINDOW_S - now if full else 0.0)
        return max(0.0, min(waits)) if waits else None

    async def take(
        self,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_wait_s: float = MAX_WAIT_S,
    ) -> str | None:
        """`acquire`，但全部滿額（#116）或被限流（#581）時等到有金鑰可用，最多等 `max_wait_s` 秒。

        要等更久（例如餘額不足）或金鑰都已停用時回傳 None。
        """
        waited = 0.0
        while (key := self.acquire()) is None:
            wait = self.wait_s()
            if wait is None or waited + wait > max_wait_s:
                return None
            await sleep(wait)
            waited += wait
        return key

    async def keys(
        self, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    ) -> AsyncIterator[str]:
        """一次請求依序要試的金鑰；第一次失敗後超過 `MAX_WAIT_S` 秒就不再試，不會一直重試。

        從第一次失敗開始算：排隊的時間、供應商自己等十幾秒才拒絕的時間都不能算進去（#617）。
        """
        deadline: float | None = None
        left = MAX_WAIT_S
        while left >= 0:
            if (key := await self.take(sleep=sleep, max_wait_s=left)) is None:
                return
            yield key
            if deadline is None:
                deadline = self._clock() + MAX_WAIT_S
            left = deadline - self._clock()

    def report(self, key: str, status: int | None) -> None:
        """請求失敗時回報：429、402 冷卻、401 停用，其他狀態不影響這把金鑰。"""
        if status == 429:
            self._cooling_until[key] = self._clock() + self._limited_s
            log.warning("金鑰被限流，暫停使用", provider=self._name, last4=last4(key))
        elif status == 402:
            # 儲值後就能再用，所以是冷卻不是停用
            self._cooling_until[key] = self._clock() + self._cooldown_s
            log.error("金鑰餘額不足，暫停使用", provider=self._name, last4=last4(key))
        elif status == 401:
            self._disabled.add(key)
            log.error("金鑰無效，已停用", provider=self._name, last4=last4(key))


class PooledProvider:
    """`ChatProvider`：每次請求從 `KeyPool` 取一把金鑰。

    429 / 402 / 401 且還沒收到任何內容時，換下一把重試；全部被限流時等一下再試
    （#581）。已經開始串流就不重試（內容會重複）。
    金鑰都用完時丟可重試的 `ProviderError`，讓 Router 換備援模型（#89）。
    """

    def __init__(
        self,
        pool: KeyPool,
        make: Callable[[str], ChatProvider],
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._pool = pool
        self._make = make
        self._sleep = sleep
        self._by_key: dict[str, ChatProvider] = {}

    def __repr__(self) -> str:
        return f"PooledProvider({self._pool!r})"

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        async for key in self._pool.keys(sleep=self._sleep):
            if key not in self._by_key:
                self._by_key[key] = self._make(key)
            started = False
            try:
                with self._pool.ticket(key) as places:
                    queued = False
                    async for place in places:
                        queued = True
                        yield ChatChunk(queued=place)
                    if queued:
                        yield ChatChunk(queued=0)
                    async for chunk in self._by_key[key].stream(request):
                        started = True
                        yield chunk
                return
            except ProviderError as exc:
                if exc.status not in KEY_STATUSES:
                    raise
                self._pool.report(key, exc.status)
                if started:
                    raise
        raise ProviderError("沒有可用的金鑰（冷卻中、餘額不足或已停用）", retryable=True)


class PooledImageProvider:
    """`ImageProvider`：每次請求從 `KeyPool` 取一把金鑰，429 / 402 / 401 換下一把重試（#125）。"""

    def __init__(
        self,
        pool: KeyPool,
        make: Callable[[str], ImageProvider],
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._pool = pool
        self._make = make
        self._sleep = sleep

    def __repr__(self) -> str:
        return f"PooledImageProvider({self._pool!r})"

    async def generate(self, prompt: str, *, image: str | None = None) -> str:
        async for key in self._pool.keys(sleep=self._sleep):
            try:
                async with self._pool.slot(key):
                    return await self._make(key).generate(prompt, image=image)
            except ProviderError as exc:
                if exc.status not in KEY_STATUSES:
                    raise
                self._pool.report(key, exc.status)
        raise ProviderError("沒有可用的金鑰（冷卻中、餘額不足或已停用）", retryable=True)
