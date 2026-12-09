"""一個供應商的多把金鑰：輪流使用，429 冷卻、401 停用（05 §2、#65）。

金鑰從 `key_ref` 指向的環境變數讀（逗號分隔多把），不進 DB。日誌只記末四碼。
401 時私訊 Owner 是 P2（#65 決定 4），P1 先記 error 日誌。
"""

import os
import re
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence

import structlog

from shield_ai.providers.base import ChatChunk, ChatProvider, ChatRequest, ProviderError

log = structlog.get_logger(__name__)

KEY_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]*_API_KEYS?")
"""`key_ref` 可以指向的環境變數名稱：必須以 `_API_KEY` 或 `_API_KEYS` 結尾（#97 審查）。

目錄的金鑰會當成 `Authorization` 送到供應商的 `base_url`。限制名稱，避免打錯字或擁有者帳號
被盜時，把 `DISCORD_TOKEN`、`MASTER_KEY` 這類主機機密送到第三方。
"""

COOLDOWN_S = 60.0
"""429 之後這把金鑰暫停使用的秒數。"""


def last4(key: str) -> str:
    """日誌與介面只顯示末四碼。"""
    return "…" + key[-4:]


class KeyPool:
    def __init__(
        self,
        keys: Sequence[str],
        *,
        name: str = "",
        cooldown_s: float = COOLDOWN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._keys = list(dict.fromkeys(keys))
        self._name = name
        self._cooldown_s = cooldown_s
        self._clock = clock
        self._next = 0
        self._cooling_until: dict[str, float] = {}
        self._disabled: set[str] = set()

    @classmethod
    def from_env(
        cls,
        key_ref: str | None,
        *,
        environ: Mapping[str, str] = os.environ,
        name: str = "",
        extra: Sequence[str] = (),
    ) -> "KeyPool":
        """環境變數裡逗號分隔的金鑰，再接上 `extra`（`/admin` 貼上的，#104）。"""
        raw = environ.get(key_ref, "") if key_ref else ""
        return cls([*(k.strip() for k in raw.split(",") if k.strip()), *extra], name=name)

    def __repr__(self) -> str:
        # 不印出金鑰
        return f"KeyPool({self._name!r}, keys={len(self._keys)})"

    def __len__(self) -> int:
        return len(self._keys)

    def acquire(self) -> str | None:
        """輪到的下一把可用金鑰；全部冷卻中或已停用時是 None。"""
        now = self._clock()
        count = len(self._keys)
        for i in range(count):
            key = self._keys[(self._next + i) % count]
            if key in self._disabled or self._cooling_until.get(key, 0.0) > now:
                continue
            self._next = (self._next + i + 1) % count
            return key
        return None

    def report(self, key: str, status: int | None) -> None:
        """請求失敗時回報：429 冷卻、401 停用，其他狀態不影響這把金鑰。"""
        if status == 429:
            self._cooling_until[key] = self._clock() + self._cooldown_s
            log.warning("金鑰被限流，暫停使用", provider=self._name, last4=last4(key))
        elif status == 401:
            self._disabled.add(key)
            log.error("金鑰無效，已停用", provider=self._name, last4=last4(key))


class PooledProvider:
    """`ChatProvider`：每次請求從 `KeyPool` 取一把金鑰。

    429 / 401 且還沒收到任何內容時，換下一把重試；已經開始串流就不重試（內容會重複）。
    金鑰都用完時丟可重試的 `ProviderError`，讓 Router 換備援模型（#89）。
    """

    def __init__(self, pool: KeyPool, make: Callable[[str], ChatProvider]) -> None:
        self._pool = pool
        self._make = make
        self._by_key: dict[str, ChatProvider] = {}

    def __repr__(self) -> str:
        return f"PooledProvider({self._pool!r})"

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        while (key := self._pool.acquire()) is not None:
            if key not in self._by_key:
                self._by_key[key] = self._make(key)
            started = False
            try:
                async for chunk in self._by_key[key].stream(request):
                    started = True
                    yield chunk
                return
            except ProviderError as exc:
                if exc.status not in (401, 429):
                    raise
                self._pool.report(key, exc.status)
                if started:
                    raise
        raise ProviderError("沒有可用的金鑰（冷卻中或已停用）", retryable=True)
