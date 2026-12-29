"""搜尋來源：把關鍵字變成網址清單（#626）。網頁的內容由 `web_search` 自己打開來讀，來源可以替換。

- 自架的 SearXNG 是主力，只給標題、網址與摘要；Exa 是備用，還會附上全文（#639）。
  SearXNG 先問 Yahoo，被擋或沒有結果才問 DuckDuckGo：後者很容易要求真人驗證。
- 兩個的位址都來自設定，不是使用者給的網址，所以不經過 netguard。
- 金鑰只放在 header；金鑰、SearXNG 的位址與關鍵字都不寫進日誌或錯誤訊息。
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import aiohttp
import structlog
from yarl import URL

log = structlog.get_logger(__name__)

EXA_BASE_URL = "https://api.exa.ai"
PAGE_TEXT_CHARS = 50_000
"""每一頁最多拿幾個字的全文。"""
TIMEOUT_S = 15
SEARXNG_TIMEOUT_S = 8
"""平常不到 1 秒；太久就改用備用來源。"""
SEARXNG_ENGINES = {"yahoo": "all", "duckduckgo": "zh-TW"}
"""搜尋網站 → 語言；依順序問，有結果就停。

Yahoo 不限語言：SearXNG 的 Yahoo 不分繁簡，`zh-TW` 會變成只找簡體中文的網頁（#657）。
"""
EXA_LOCATION = "TW"
"""Exa 依使用者的地區調整結果；使用者大多在台灣。"""
SEARXNG_PAUSE_S = 300
"""失敗後多久不再試：DuckDuckGo 要求真人驗證時，實測約 5 分鐘後恢復。"""


@dataclass(frozen=True, slots=True)
class Hit:
    url: str
    title: str
    snippet: str = ""
    date: str = ""
    text: str = ""
    """來源順便給的全文，可能不完整；自己打不開網頁時才用。"""


class SearchError(Exception):
    """搜尋失敗；內容是給模型看的說明。"""


SearchSource = Callable[[str, int], Awaitable[list[Hit]]]
"""`(關鍵字, 最多幾筆) -> 結果`；失敗時丟出 `SearchError`。"""


def _readable(url: object) -> bool:
    """網頁的網址，而且格式正確：`https://a:b/` 這種會讓後面讀網域時出錯。"""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    try:
        URL(url)
    except ValueError:
        return False
    return True


def searxng_source(
    http: aiohttp.ClientSession,
    base_url: str,
    *,
    proxy: str | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> SearchSource:
    """`proxy` 是連到私人網路用的 HTTP proxy。

    一次只送一個查詢：短時間搜太多次會被要求真人驗證。擋掉的搜尋網站 `SEARXNG_PAUSE_S` 內
    不再問，其他的照常；連不到 SearXNG 時全部暫停。
    """
    turn = asyncio.Lock()
    paused_until = dict.fromkeys(SEARXNG_ENGINES, float("-inf"))

    async def search(query: str, count: int) -> list[Hit]:
        async with turn:
            blocked = False
            for engine, language in SEARXNG_ENGINES.items():
                if clock() < paused_until[engine]:
                    blocked = True
                    continue
                try:
                    hits, refused = await _ask_searxng(
                        http, base_url, proxy, query, engine, language
                    )
                except SearchError:
                    # 連不到 SearXNG，換一個搜尋網站也沒用
                    paused_until.update(dict.fromkeys(SEARXNG_ENGINES, clock() + SEARXNG_PAUSE_S))
                    raise
                if hits:
                    return hits[:count]
                if refused:
                    blocked = True
                    paused_until[engine] = clock() + SEARXNG_PAUSE_S
            if blocked:
                raise SearchError("搜尋服務暫時無法使用，請稍後再試。")
            return []

    return search


async def _ask_searxng(
    http: aiohttp.ClientSession,
    base_url: str,
    proxy: str | None,
    query: str,
    engine: str,
    language: str,
) -> tuple[list[Hit], bool]:
    """`(結果, 是不是被搜尋網站擋掉)`；連不到 SearXNG 時丟出 `SearchError`。"""
    try:
        async with http.get(
            f"{base_url.rstrip('/')}/search",
            params={"q": query, "format": "json", "engines": engine, "language": language},
            proxy=proxy,
            timeout=aiohttp.ClientTimeout(total=SEARXNG_TIMEOUT_S),
        ) as resp:
            if resp.status >= 400:
                log.warning("searxng_failed", status=resp.status)
                raise SearchError(f"搜尋服務暫時無法使用（HTTP {resp.status}），請稍後再試。")
            data = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
        log.warning("searxng_failed", error=type(exc).__name__)
        raise SearchError("搜尋服務連線失敗，請稍後再試。") from None
    data = data if isinstance(data, dict) else {}
    hits = [
        Hit(
            result["url"],
            str(result.get("title") or result["url"]),
            str(result.get("content") or ""),
            str(result.get("publishedDate") or "")[:10],
        )
        for result in data.get("results") or []
        if _readable(result.get("url"))
    ]
    refused = data.get("unresponsive_engines")
    if not hits and refused:
        log.warning("searxng_failed", engines=refused)
    elif not hits:
        log.info("searxng_empty", engine=engine)
    return hits, bool(refused)


def exa_source(
    http: aiohttp.ClientSession, api_key: str, *, base_url: str = EXA_BASE_URL
) -> SearchSource:
    async def search(query: str, count: int) -> list[Hit]:
        # 前 10 筆的摘錄與全文不另外收費
        body = {
            "query": query,
            "numResults": count,
            "type": "auto",
            "userLocation": EXA_LOCATION,
            "contents": {"highlights": True, "text": {"maxCharacters": PAGE_TEXT_CHARS}},
        }
        try:
            async with http.post(
                f"{base_url}/search",
                json=body,
                headers={"x-api-key": api_key},
                timeout=aiohttp.ClientTimeout(total=TIMEOUT_S),
            ) as resp:
                if resp.status >= 400:
                    raise _status_error(resp.status)
                data = await resp.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
            log.warning("web_search_failed", error=type(exc).__name__)
            raise SearchError("搜尋服務連線失敗，請稍後再試。") from None
        results = data.get("results") if isinstance(data, dict) else None
        return _exa_hits(results if isinstance(results, list) else [])

    return search


def _exa_hits(results: list[dict[str, object]]) -> list[Hit]:
    hits: list[Hit] = []
    for result in results:
        url = result.get("url")
        if not isinstance(url, str) or not _readable(url):
            continue
        date, text, highlights = (result.get(k) for k in ("publishedDate", "text", "highlights"))
        parts = highlights if isinstance(highlights, list) else []
        hits.append(
            Hit(
                url,
                str(result.get("title") or url),
                " … ".join(part for part in parts if isinstance(part, str)),
                date[:10] if isinstance(date, str) else "",
                text if isinstance(text, str) else "",
            )
        )
    return hits


def _status_error(status: int) -> SearchError:
    if status in (401, 403):
        # 金鑰設定錯誤：模型重試也沒用
        log.error("web_search_auth_failed", status=status)
        return SearchError("搜尋服務目前無法使用（設定錯誤），請不要再呼叫 web_search。")
    if status == 429:
        return SearchError("搜尋次數暫時超過上限，請稍後再試，或直接用已知的資訊回答。")
    log.warning("web_search_failed", status=status)
    return SearchError(f"搜尋服務暫時無法使用（HTTP {status}），請稍後再試。")
