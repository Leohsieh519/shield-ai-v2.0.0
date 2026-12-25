"""`web_search`：用 Exa 搜尋網路（docs/06-skills-extensions-tools.md §2.1、§2.3）。

- 只回傳標題、網址、日期、摘錄；需要全文時模型再用 `fetch_url`。
- 全文一起拿（Exa 不另外收費）放進 `PageCache`：`fetch_url` 讀同一頁時不用重抓，
  也不怕網站擋掉自動讀取（#623）。
- 結果是外部內容，一律包成 `untrusted`（01 §6.3）。錯誤都變成工具結果，讓模型自己決定下一步。
- Exa 是固定的 API 網址，不是使用者給的網址，所以不經過 netguard。
- 金鑰只放在 header，不寫進日誌或錯誤訊息。
"""

from typing import TYPE_CHECKING, Any

import aiohttp
import structlog
from pydantic import BaseModel, Field

from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.pages import Page, PageCache

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

log = structlog.get_logger(__name__)

EXA_BASE_URL = "https://api.exa.ai"
HIGHLIGHT_CHARS = 600
"""每筆結果的摘錄字數上限。"""
PAGE_TEXT_CHARS = 50_000
"""每一頁最多拿幾個字的全文。"""
SHORT_PAGE_CHARS = 2000
"""全文比這個短時可能只有開頭（實測大英百科只拿得到 1000 字），`fetch_url` 會先自己抓。"""
PARTIAL = "這是搜尋服務存的內容，可能不完整。"
TIMEOUT_S = 15


class WebSearchArgs(BaseModel):
    query: str = Field(min_length=1, max_length=500, description="Search keywords or question")
    max_results: int = Field(default=5, ge=1, le=10, description="Maximum number of results")


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_results(results: list[dict[str, Any]]) -> tuple[str, tuple[str, ...]]:
    """Exa 的 `results` → `(給模型讀的文字, 來源網址)`。"""
    blocks: list[str] = []
    urls: list[str] = []
    for result in results:
        url = result.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            continue
        urls.append(url)
        lines = [f"[{len(urls)}] {_clip(str(result.get('title') or url), 200)}", url]
        date = result.get("publishedDate")
        if isinstance(date, str) and date:
            lines.append(f"日期：{date[:10]}")
        highlights = [h for h in result.get("highlights") or [] if isinstance(h, str)]
        if highlights:
            lines.append(_clip(" … ".join(highlights), HIGHLIGHT_CHARS))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks), tuple(urls)


def _keep(pages: PageCache, session_id: str, results: list[dict[str, Any]]) -> None:
    for result in results:
        url, text = result.get("url"), result.get("text")
        if isinstance(url, str) and isinstance(text, str) and text:
            complete = SHORT_PAGE_CHARS <= len(text) < PAGE_TEXT_CHARS
            pages.put(session_id, url, Page(url, text, "" if complete else PARTIAL, complete))


def _error(message: str) -> ToolResult:
    return ToolResult(message, is_error=True)


def _status_error(status: int) -> ToolResult:
    if status in (401, 403):
        # 金鑰設定錯誤：模型重試也沒用
        log.error("web_search_auth_failed", status=status)
        return _error("搜尋服務目前無法使用（設定錯誤），請不要再呼叫 web_search。")
    if status == 429:
        return _error("搜尋次數暫時超過上限，請稍後再試，或直接用已知的資訊回答。")
    log.warning("web_search_failed", status=status)
    return _error(f"搜尋服務暫時無法使用（HTTP {status}），請稍後再試。")


async def _search(
    http: aiohttp.ClientSession,
    pages: PageCache,
    base_url: str,
    api_key: str,
    args: WebSearchArgs,
    ctx: ToolContext,
) -> ToolResult:
    body = {
        "query": args.query,
        "numResults": args.max_results,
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
                return _status_error(resp.status)
            data = await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
        log.warning("web_search_failed", error=type(exc).__name__)
        return _error("搜尋服務連線失敗，請稍後再試。")

    results = data.get("results") if isinstance(data, dict) else None
    results = results if isinstance(results, list) else []
    _keep(pages, ctx.session_id, results)
    text, urls = format_results(results)
    if not urls:
        return ToolResult(f"沒有找到「{args.query}」的相關結果，可以換個關鍵字再試。")
    return ToolResult.untrusted(text, source="web_search", sources=urls)


def make_web_search(
    http: aiohttp.ClientSession, api_key: str, pages: PageCache, *, base_url: str = EXA_BASE_URL
) -> ToolSpec:
    """`http` 由呼叫端建立並負責關閉。"""

    async def run(args: WebSearchArgs, ctx: ToolContext) -> ToolResult:
        return await _search(http, pages, base_url, api_key, args, ctx)

    return ToolSpec(
        name="web_search",
        description="Search the web; returns titles, URLs and snippets.",
        when_to_use=(
            "the user asks to look something up or check it, even stable knowledge; news, prices, "
            "recent events or facts you are unsure of. Read a result in full with fetch_url."
        ),
        when_not_to_use=(
            "stable knowledge the user did not ask you to look up. Taiwan weather and warnings: "
            "use cwa_* or ncdr_alerts."
        ),
        args_model=WebSearchArgs,
        func=run,
        risk=Risk.READ_EXTERNAL,
        flag="tools.web_search",
        timeout_s=20,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec | None:
    if deps.exa_key is None:
        log.warning("未設定 EXA_API_KEY，不提供 web_search")
        return None
    # Exa 是固定的 API 網址，用一般 session；web 是給任意網址用的 netguard session
    return make_web_search(deps.http, deps.exa_key, deps.pages)
