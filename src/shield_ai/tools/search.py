"""搜尋來源：把關鍵字變成網址清單（#626）。網頁的內容由 `web_search` 自己打開來讀，來源可以替換。

- Exa 是固定的 API 網址，不是使用者給的網址，所以不經過 netguard。
- 金鑰只放在 header，不寫進日誌或錯誤訊息。
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import aiohttp
import structlog

log = structlog.get_logger(__name__)

EXA_BASE_URL = "https://api.exa.ai"
PAGE_TEXT_CHARS = 50_000
"""每一頁最多拿幾個字的全文。"""
TIMEOUT_S = 15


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


def exa_source(
    http: aiohttp.ClientSession, api_key: str, *, base_url: str = EXA_BASE_URL
) -> SearchSource:
    async def search(query: str, count: int) -> list[Hit]:
        # 前 10 筆的摘錄與全文不另外收費
        body = {
            "query": query,
            "numResults": count,
            "type": "auto",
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
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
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
