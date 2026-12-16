"""`web_search`：用 Exa 搜尋網路（docs/06-skills-extensions-tools.md §2.1、§2.3）。

- 只取標題、網址、日期、摘錄，回傳精簡文字；需要全文時模型再用 `fetch_url`。
- 結果是外部內容，一律包成 `untrusted`（01 §6.3）。錯誤都變成工具結果，讓模型自己決定下一步。
- Exa 是固定的 API 網址，不是使用者給的網址，所以不經過 netguard。
- 金鑰只放在 header，不寫進日誌或錯誤訊息。
"""

from typing import TYPE_CHECKING, Any

import aiohttp
import structlog
from pydantic import BaseModel, Field

from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

log = structlog.get_logger(__name__)

EXA_BASE_URL = "https://api.exa.ai"
HIGHLIGHT_CHARS = 600
"""每筆結果的摘錄字數上限。"""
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
    http: aiohttp.ClientSession, base_url: str, api_key: str, args: WebSearchArgs
) -> ToolResult:
    body = {
        "query": args.query,
        "numResults": args.max_results,
        "type": "auto",
        "contents": {"highlights": True},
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
    text, urls = format_results(results if isinstance(results, list) else [])
    if not urls:
        return ToolResult(f"沒有找到「{args.query}」的相關結果，可以換個關鍵字再試。")
    return ToolResult.untrusted(text, source="web_search", sources=urls)


def make_web_search(
    http: aiohttp.ClientSession, api_key: str, *, base_url: str = EXA_BASE_URL
) -> ToolSpec:
    """`http` 由呼叫端建立並負責關閉。"""

    async def run(args: WebSearchArgs, ctx: ToolContext) -> ToolResult:
        return await _search(http, base_url, api_key, args)

    return ToolSpec(
        name="web_search",
        description="Search the web; returns titles, URLs and snippets.",
        when_to_use=(
            "the answer depends on current or changing information: news, prices, releases, recent "
            "events, schedules, or facts you are unsure of; also to find sources. To read a result "
            "in full, call fetch_url on its URL."
        ),
        when_not_to_use=(
            "stable knowledge (concepts, code, history), casual chat or writing tasks: answer "
            "directly. Taiwan weather and weather warnings: use cwa_forecast, cwa_observation or "
            "ncdr_alerts."
        ),
        examples=(
            ToolExample("「最新的 Python 是哪一版」", {"query": "Python latest release"}),
            ToolExample("「這週有什麼科技新聞」", {"query": "科技新聞 本週"}),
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
    return make_web_search(deps.http, deps.exa_key)
