"""`web_search`：搜尋網路，並直接讀前幾個網頁（docs/06-skills-extensions-tools.md §2.1、§2.3）。

- 搜尋來源（`tools/search.py`）只負責給網址，網頁由程式自己打開（#626）：
  前面的結果同時開，打不開、和讀過的是同一篇時換下一個，直到讀到 `READ_PAGES` 頁；
  同一個網站最多讀 `MAX_PER_SITE` 頁。
- 有備用來源時，主力失敗、結果太少，或讀得到的網頁太少，就再問備用一次（#639）；
  哪一個當主力可以在 `/admin` 換。
- 先讀哪些網站、哪些不使用也在 `/admin` 設定（`tools/sites.py`，#657）。
- 每一頁只給和關鍵字有關的段落，合計約 `RESULT_CHARS` 字；其他結果只列標題、網址與摘要，
  需要時模型再用 `fetch_url` 打開。
- 結果是外部內容，一律包成 `untrusted`（01 §6.3）。錯誤都變成工具結果，讓模型自己決定下一步。
"""

import asyncio
import contextlib
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from itertools import chain
from typing import TYPE_CHECKING

import aiohttp
import structlog
from pydantic import BaseModel, Field
from yarl import URL

from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.builtin.fetch_url import THIN_TEXT_CHARS, open_page
from shield_ai.tools.pages import Page, PageCache
from shield_ai.tools.passages import find_passages
from shield_ai.tools.search import Hit, SearchError, SearchSource, exa_source, searxng_source
from shield_ai.tools.sites import BLOCKED_NOTE, SiteOrder, SiteOrderSource, no_order

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

log = structlog.get_logger(__name__)

RESULTS = 10
"""每次搜尋拿幾筆（Exa 10 筆以內同價）。"""
READ_PAGES = 5
MAX_PER_SITE = 2
MIN_RESULTS = 5
MIN_PAGES = 3
"""結果或讀到的網頁比這個少時，再問備用來源。"""
RESULT_CHARS = 8000
"""一次搜尋讀到的內容合計大約幾個字。"""
SNIPPET_CHARS = 200
PARTIAL = "這是搜尋服務存的內容，可能不完整。"
UNOPENED = "（打不開）"
PAGE_TIMEOUT_S = 8
READ_TIMEOUT_S = 20
"""過了這麼久就不再換下一個網頁。"""
MAX_OPENING = 6
"""所有搜尋加起來同時開幾個網頁（主機只有 512 MB 記憶體）。"""


class WebSearchArgs(BaseModel):
    query: str = Field(
        min_length=1,
        max_length=500,
        description=(
            "Search keywords or question, in the language of the pages you want; "
            "also used to pick the relevant passages"
        ),
    )
    all_sites: bool = Field(
        default=False,
        description=(
            "Also use sources that are normally left out, such as state-controlled media. "
            "Only when the user explicitly asks what such a source says"
        ),
    )


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _candidates(hits: list[Hit]) -> list[Hit]:
    sites: Counter[str] = Counter()
    chosen: list[Hit] = []
    for hit in hits:
        site = (URL(hit.url).host or "").removeprefix("www.")
        sites[site] += 1
        if sites[site] <= MAX_PER_SITE:
            chosen.append(hit)
    return chosen


class _Reader:
    """打開一次搜尋的前幾個網頁。"""

    def __init__(
        self,
        web: aiohttp.ClientSession,
        pages: PageCache,
        session_id: str,
        opening: asyncio.Semaphore,
        pasted: Callable[[str, str], bool],
    ) -> None:
        self._web = web
        self._pages = pages
        self._session_id = session_id
        self._opening = opening
        self._pasted = pasted
        self._deadline = asyncio.get_running_loop().time() + READ_TIMEOUT_S
        self.tried: dict[str, Page | None] = {}
        """試過的網址 → 內容；打不開的是 None。"""

    def found(self) -> int:
        """讀到幾頁。"""
        return sum(page is not None for page in self.tried.values())

    def late(self) -> bool:
        return asyncio.get_running_loop().time() > self._deadline

    def keep(self, hits: list[Hit]) -> None:
        """先留著搜尋服務給的全文；剛才打不開的，有全文就再試一次。"""
        for hit in hits:
            if not hit.text or self._pasted(self._session_id, hit.url):
                continue
            known = self._pages.get(self._session_id, hit.url)
            if known is None or not known.fetched:
                page = Page(hit.url, hit.text, PARTIAL, fetched=False)
                self._pages.put(self._session_id, hit.url, page)
            if self.tried.get(hit.url) is None:
                self.tried.pop(hit.url, None)

    async def read(self, hits: list[Hit], limit: int = READ_PAGES) -> None:
        """讀到 `limit` 頁為止；可以換一批結果接著讀。和別的結果是同一篇的從 `hits` 拿掉。"""
        # 使用者貼的連結要審查，留給 `fetch_url` 打開（#691）
        waiting = iter(
            [
                hit
                for hit in _candidates(hits)
                if hit.url not in self.tried and not self._pasted(self._session_id, hit.url)
            ]
        )
        copies: set[str] = set()
        missing = limit - self.found()
        await asyncio.gather(*(self._one(waiting, copies) for _ in range(missing)))
        hits[:] = [hit for hit in hits if hit.url not in copies]

    async def _one(self, waiting: Iterator[Hit], copies: set[str]) -> None:
        """讀到一頁為止，打不開或同一篇的換下一個。"""
        for hit in waiting:
            page = await self._open(hit)
            # 短網址和正式網址都出現在結果裡時，會重導到同一頁
            if page is not None and any(
                other is not None and (other.url == page.url or other.text == page.text)
                for other in self.tried.values()
            ):
                copies.add(hit.url)
                continue
            self.tried[hit.url] = page
            if page is not None or self.late():
                return

    async def _open(self, hit: Hit) -> Page | None:
        page: Page | str | None
        async with self._opening:
            try:
                async with asyncio.timeout(PAGE_TIMEOUT_S):
                    page = await open_page(self._web, self._pages, self._session_id, hit.url)
            except TimeoutError:
                page = self._pages.get(self._session_id, hit.url)
        if not isinstance(page, Page) or len(page.text) < THIN_TEXT_CHARS:
            return None
        return page


def _shown(hit: Hit, page: Page, query: str, limit: int) -> str:
    """一頁裡和關鍵字有關的內容。"""
    if len(page.text) <= limit:
        return page.text
    found = find_passages(page.text, query, limit, brief=True, links=page.link_lines)
    if not found:
        snippet = f"〔摘要〕\n{_clip(hit.snippet, limit // 2)}\n\n" if hit.snippet else ""
        found = f"{snippet}〔開頭〕\n{page.text[: limit - len(snippet)]}"
    return f"{found}\n（全文共 {len(page.text)} 字）"


def format_results(
    hits: list[Hit], tried: dict[str, Page | None], query: str, order: SiteOrder
) -> str:
    """給模型讀的文字；讀過的在前面，照 `hits` 的順序編號。大的網頁要一些 CPU。"""
    blocks: list[str] = []
    left = RESULT_CHARS
    opened = [(hit, page) for hit in hits if (page := tried.get(hit.url)) is not None]
    for index, (hit, page) in enumerate(opened, start=1):
        # 前面的網頁很短時，剩下的篇幅分給後面的
        shown = _shown(hit, page, query, left // (len(opened) - index + 1))
        left -= len(shown)
        note = f"\n（{page.note}）" if page.note else ""
        if order.tier(hit.url) == "blocked":
            note += f"\n（{BLOCKED_NOTE}。）"
        date = f"\n日期：{hit.date}" if hit.date else ""
        blocks.append(f"[{index}] {_clip(hit.title, 200)}\n{hit.url}{date}\n{shown}{note}")
    if opened:
        blocks.append("（要看某一頁的其他部分，用 fetch_url 的 find 或 offset。）")
    lines = [
        f"- {UNOPENED if hit.url in tried else ''}{_clip(hit.title, 100)}：{hit.url}"
        f"\n  {_clip(hit.snippet, SNIPPET_CHARS)}".rstrip()
        for hit in hits
        if tried.get(hit.url) is None
    ]
    if lines:
        blocks.append("其他結果（還沒讀，需要時用 fetch_url 打開）：\n" + "\n".join(lines))
    return "\n\n".join(blocks)


def _merge(*groups: list[Hit]) -> list[Hit]:
    """接在一起，同一個網址只留第一次出現的。"""
    merged: dict[str, Hit] = {}
    for hit in chain(*groups):
        merged.setdefault(hit.url, hit)
    return list(merged.values())


def make_web_search(
    source: SearchSource,
    web: aiohttp.ClientSession,
    pages: PageCache,
    backup: SearchSource | None = None,
    backup_first: Callable[[], Awaitable[bool]] | None = None,
    site_order: SiteOrderSource = no_order,
    pasted: Callable[[str, str], bool] = lambda session_id, url: False,
) -> ToolSpec:
    """`web` 必須來自 `netguard.create_session()`：網頁的網址是搜尋結果給的。

    `backup_first`：每次搜尋前問，要不要把主力和備用對調。`site_order`：網站的順序，也是每次問。
    `pasted(session_id, url)`：是不是使用者這一回合貼的連結。
    """
    opening = asyncio.Semaphore(MAX_OPENING)

    async def find(
        source: SearchSource, backup: SearchSource | None, query: str, order: SiteOrder
    ) -> tuple[list[Hit], str]:
        """`(結果, 為什麼問了備用來源)`；兩個都失敗時丟出 `SearchError`。"""
        if backup is None:
            return await source(query, RESULTS), ""
        try:
            hits = await source(query, RESULTS)
        except SearchError:
            return await backup(query, RESULTS), "failed"
        if sum(order.tier(hit.url) not in ("last", "blocked") for hit in hits) >= MIN_RESULTS:
            return hits, ""
        try:
            return _merge(await backup(query, RESULTS), hits), "few_results"
        except SearchError:
            return hits, "few_results"

    async def read_preferred(reader: _Reader, hits: list[Hit], order: SiteOrder) -> None:
        """先不讀排在最後的網站；同一篇的從 `hits` 拿掉。"""
        last = [hit for hit in hits if order.tier(hit.url) == "last"]
        preferred = [hit for hit in hits if order.tier(hit.url) != "last"]
        await reader.read(preferred)
        hits[:] = preferred + last

    async def run(args: WebSearchArgs, ctx: ToolContext) -> ToolResult:
        first, second = source, backup
        swapped = backup is not None and backup_first is not None and await backup_first()
        if backup is not None and swapped:
            first, second = backup, source
        listed = await site_order()
        order = SiteOrder() if args.all_sites else listed
        try:
            found, reason = await find(first, second, args.query, order)
        except SearchError as exc:
            return ToolResult(str(exc), is_error=True)
        hits = order.arrange(found)
        dropped = len(found) - len(hits)
        if not hits:
            why = "，找到的都是管理者設定不使用的來源" if dropped else ""
            return ToolResult(
                f"沒有找到「{args.query}」的相關結果{why}，可以換個關鍵字或換一種語言再試。"
            )
        reader = _Reader(web, pages, ctx.session_id, opening, pasted)
        reader.keep(hits)
        await read_preferred(reader, hits, order)
        tried = reader.tried
        # 整個工具有時間上限，前面已經花太久就用現有的
        if second is not None and not reason and reader.found() < MIN_PAGES and not reader.late():
            reason = "few_pages"
            with contextlib.suppress(SearchError):
                more = await second(args.query, RESULTS)
                kept = order.arrange(more)
                dropped += len(more) - len(kept)
                hits = order.arrange(
                    _merge([hit for hit in hits if tried.get(hit.url) is not None], kept, hits)
                )
                reader.keep(kept)
                await read_preferred(reader, hits, order)
        if reader.found() < MIN_PAGES and not reader.late():
            await reader.read(hits, MIN_PAGES)  # 其他來源不夠，才讀排在最後的
        pages.add_searched(ctx.session_id, [hit.url for hit in hits])
        read = tuple(hit.url for hit in hits if tried.get(hit.url) is not None)
        log.info(
            "web_search_read",
            results=len(hits),
            tried=len(tried),
            pages=len(read),
            backup=reason or None,
            swapped=swapped,
            first=sum(order.tier(url) == "first" for url in read),
            last=sum(order.tier(url) == "last" for url in read),
            dropped=dropped,
        )
        text = await asyncio.to_thread(format_results, hits, tried, args.query, listed)
        seen = tuple(hit.url for hit in hits if hit.url not in read)
        return ToolResult.untrusted(text, source="web_search", sources=read, seen=seen)

    return ToolSpec(
        name="web_search",
        description=(
            "Search the web and read the top pages; returns the relevant passages of about five "
            "pages from different sites, and lists the other results."
        ),
        when_to_use=(
            "the user asks to look something up or check it, even stable knowledge; news, prices, "
            "recent events or facts you are unsure of. Read more of a page with fetch_url."
        ),
        when_not_to_use=(
            "stable knowledge the user did not ask you to look up. Taiwan weather and warnings: "
            "use cwa_* or ncdr_alerts."
        ),
        args_model=WebSearchArgs,
        func=run,
        risk=Risk.READ_EXTERNAL,
        flag="tools.web_search",
        timeout_s=60,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec | None:
    def pasted(session_id: str, url: str) -> bool:
        return deps.inputs.link(session_id, url) is not None

    # 搜尋來源的位址來自設定，用一般 session；web 是給任意網址用的 netguard session
    exa = exa_source(deps.http, deps.exa_key) if deps.exa_key is not None else None
    if deps.searxng_url is not None:
        searxng = searxng_source(deps.http, deps.searxng_url, proxy=deps.searxng_proxy_url)
        return make_web_search(
            searxng,
            deps.web,
            deps.pages,
            backup=exa,
            backup_first=deps.exa_first,
            site_order=deps.site_order,
            pasted=pasted,
        )
    if exa is None:
        log.warning("未設定 SEARXNG_URL 或 EXA_API_KEY，不提供 web_search")
        return None
    return make_web_search(exa, deps.web, deps.pages, site_order=deps.site_order, pasted=pasted)
