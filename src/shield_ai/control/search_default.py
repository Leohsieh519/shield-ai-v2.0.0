"""預設的搜尋來源（#639）：SearXNG 與 Exa 都設定時先問哪一個，另一個當備用。

存在 `runtime_settings` 的 `search_default`，值是 `searxng` 或 `exa`；沒設定是 `searxng`。
每次搜尋前讀，改了不用重啟。稽核的 action 是 `search.default`。誰能操作由呼叫端檢查。
"""

from datetime import UTC, datetime
from typing import Literal, get_args

import structlog

from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import Change

log = structlog.get_logger(__name__)

SEARCH_DEFAULT = "search_default"
Source = Literal["searxng", "exa"]


class SearchDefault:
    def __init__(self, repo: AccessRepo, *, switchable: bool) -> None:
        """`switchable`：兩個來源都有設定，才有得選。"""
        self._repo = repo
        self.switchable = switchable

    async def current(self) -> Source:
        value = (await self._repo.runtime([SEARCH_DEFAULT])).get(SEARCH_DEFAULT)
        return "exa" if value == "exa" else "searxng"

    async def exa_first(self) -> bool:
        """`web_search` 每次搜尋前問的；讀不到時照預設，不影響搜尋。"""
        try:
            return await self.current() == "exa"
        except Exception as exc:
            log.warning("search_default_unreadable", error=type(exc).__name__)
            return False

    async def set(self, source: Source, *, actor_id: int) -> bool:
        """和稽核同一個交易；本來就是這個時不寫，回傳 False。"""
        if source not in get_args(Source):
            raise ValueError(f"沒有這個搜尋來源：{source}")
        return await self._repo.set_runtime(
            SEARCH_DEFAULT,
            source,
            change=Change(actor_id, "search.default", f"runtime:{SEARCH_DEFAULT}", None),
            now=datetime.now(UTC),
            only_if=lambda value: (value or "searxng") != source,
        )
