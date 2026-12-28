"""網站的順序（#657）：搜尋時先讀哪些、哪些往後排、哪些不使用。

名單由開發者在 `/admin` 設定（`control/search_sites.py`），這裡只負責比對與排序。
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, get_args

from yarl import URL

from shield_ai.tools.search import Hit

Tier = Literal["first", "later", "last", "blocked"]
TIERS: tuple[Tier, ...] = get_args(Tier)

BLOCKED_NOTE = (
    "管理者設定不使用這個來源，使用者明確要看才引用；"
    "要寫明這是誰的說法（例如某國的官方媒體），不要當成已查證的事實"
)
"""結果裡出現不使用的來源時，給模型看的說明。"""


@dataclass(frozen=True, slots=True)
class SiteOrder:
    first: tuple[str, ...] = ()
    """最先讀。"""
    later: tuple[str, ...] = ()
    """排在沒設定的後面。"""
    last: tuple[str, ...] = ()
    """其他來源不夠時才讀。"""
    blocked: tuple[str, ...] = ()
    """不讀也不列出。"""

    def tier(self, url: str) -> Tier | None:
        """網域或上層網域在哪一欄；好幾個都符合時用最長的，都沒有是 None。"""
        host = (URL(url).host or "").rstrip(".").split(".")
        for start in range(len(host)):
            name = ".".join(host[start:])
            for tier in TIERS:
                if name in getattr(self, tier):
                    return tier
        return None

    def arrange(self, hits: list[Hit]) -> list[Hit]:
        """拿掉不使用的，其他照順序排；同一種的維持搜尋的順序。"""
        order: tuple[Tier | None, ...] = ("first", None, "later", "last")
        ranked = [(tier, hit) for hit in hits if (tier := self.tier(hit.url)) != "blocked"]
        return [hit for _, hit in sorted(ranked, key=lambda item: order.index(item[0]))]


SiteOrderSource = Callable[[], Awaitable[SiteOrder]]
"""每次用之前問目前的設定。"""


async def no_order() -> SiteOrder:
    """沒有設定順序。"""
    return SiteOrder()
