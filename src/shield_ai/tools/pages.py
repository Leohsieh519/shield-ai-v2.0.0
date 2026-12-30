"""這一回合拿到的網頁全文（#623）：搜尋時順便拿的、`fetch_url` 抓過的，再讀時不用重抓。

只在同一回合裡用：下一個問題要讀到最新的內容，別人的連結也不會互相看到。只放在記憶體。
"""

import asyncio
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from weakref import WeakValueDictionary

from yarl import URL

MAX_TOTAL_CHARS = 3_000_000
"""全部加起來的字數上限，超過就丟掉最舊的（主機只有 512 MB 記憶體）。"""
MAX_SESSIONS = 64
"""記得幾個回合搜尋到的網址；忘掉的只會多審查一次（#691）。"""


@dataclass(frozen=True, slots=True)
class Page:
    url: str
    """實際的網址（重導之後）。"""
    text: str
    note: str = ""
    """要告訴模型的限制，例如只讀得到一部分。"""
    links: tuple[tuple[str, str], ...] = ()
    """網頁上的連結 `(文字, 網址)`。"""
    link_lines: frozenset[str] = frozenset()
    """整行都是連結的那幾行；挑段落時分數比較低。"""
    fetched: bool = True
    """False：搜尋時順便拿到的，可能不完整；`fetch_url` 先自己抓，抓不到才用。"""

    def size(self) -> int:
        links = sum(len(text) + len(url) for text, url in self.links)
        return len(self.text) + links + sum(map(len, self.link_lines))


class PageCache:
    def __init__(self) -> None:
        self._pages: dict[tuple[str, str], Page] = {}
        self._locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._searched: OrderedDict[str, set[str]] = OrderedDict()

    def lock(self, session_id: str, url: str) -> asyncio.Lock:
        """抓網頁時拿著：同一步的幾個搜尋常找到同一頁，只抓一次。"""
        return self._locks.setdefault((session_id, same_page(url)), asyncio.Lock())

    def get(self, session_id: str, url: str) -> Page | None:
        return self._pages.get((session_id, same_page(url)))

    def put(self, session_id: str, url: str, page: Page) -> None:
        key = (session_id, same_page(url))
        self._pages.pop(key, None)  # 重新放進去，算最新的
        self._pages[key] = page
        total = sum(page.size() for page in self._pages.values())
        while total > MAX_TOTAL_CHARS:
            total -= self._pages.pop(next(iter(self._pages))).size()

    def add_searched(self, session_id: str, urls: Iterable[str]) -> None:
        """bot 自己找到的網址：`fetch_url` 打開時不用審查（#691）。"""
        self._searched.setdefault(session_id, set()).update(map(same_page, urls))
        while len(self._searched) > MAX_SESSIONS:
            self._searched.popitem(last=False)

    def searched(self, session_id: str, url: str) -> bool:
        return same_page(url) in self._searched.get(session_id, ())


def same_page(url: str) -> str:
    """中文網址有沒有編碼、有沒有 `#段落` 都算同一頁。"""
    try:
        return str(URL(url).with_fragment(None))
    except ValueError:
        return url
