"""搜尋來源的順序（#657）：優先、往後排、最後才用、不使用的網域。

存在 `runtime_settings` 的 `search_sites`，值是 `{"first": [...], "later": [...], ...}`；沒設定時
照搜尋的順序。每次搜尋前讀，改了不用重啟。稽核的 action 是 `search.sites`。
誰能操作由呼叫端檢查。
"""

import re
from datetime import UTC, datetime

import structlog

from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import Change
from shield_ai.tools.sites import TIERS, SiteOrder

log = structlog.get_logger(__name__)

SEARCH_SITES = "search_sites"
_DOMAIN = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)*")


def parse_domains(text: str) -> tuple[str, ...]:
    """一行一個網域，也可以貼網址；看不懂的丟出 `ValueError`。"""
    domains: dict[str, None] = {}
    for item in re.split(r"[\s,、，]+", text.strip().lower()):
        name = re.sub(r"^[a-z]+://", "", item).split("/")[0].removeprefix("www.").strip(".")
        if not item:
            continue
        if not _DOMAIN.fullmatch(name):
            raise ValueError(f"看不懂這個網域：{item[:60]}")
        domains[name] = None
    return tuple(domains)


class SearchSites:
    def __init__(self, repo: AccessRepo) -> None:
        self._repo = repo
        self._known = SiteOrder()

    async def current(self) -> SiteOrder:
        value = (await self._repo.runtime([SEARCH_SITES])).get(SEARCH_SITES) or {}
        self._known = SiteOrder(**{tier: tuple(value.get(tier, ())) for tier in TIERS})
        return self._known

    async def order(self) -> SiteOrder:
        """`web_search`、`fetch_url` 用的；讀不到時用上一次讀到的，不影響搜尋。"""
        try:
            return await self.current()
        except Exception as exc:
            log.warning("search_sites_unreadable", error=type(exc).__name__)
            return self._known

    async def set(self, order: SiteOrder, *, actor_id: int) -> bool:
        """和稽核同一個交易；沒有改變時不寫，回傳 False。同一個網域不能放在兩欄。"""
        value = {tier: list(getattr(order, tier)) for tier in TIERS}
        names = [name for tier in value.values() for name in tier]
        if repeated := next((name for name in names if names.count(name) > 1), None):
            raise ValueError(f"「{repeated}」放在兩欄裡，只能選一欄")
        empty: dict[str, list[str]] = {tier: [] for tier in TIERS}
        return await self._repo.set_runtime(
            SEARCH_SITES,
            value,
            change=Change(actor_id, "search.sites", f"runtime:{SEARCH_SITES}", None),
            now=datetime.now(UTC),
            only_if=lambda old: (old or empty) != value,
        )
