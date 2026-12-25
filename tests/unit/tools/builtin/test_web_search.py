"""web_search 測試：本機 fake Exa server，不打真實 API。"""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.tools.base import Risk, ToolContext, ToolResult
from shield_ai.tools.builtin.web_search import (
    HIGHLIGHT_CHARS,
    PAGE_TEXT_CHARS,
    PARTIAL,
    SHORT_PAGE_CHARS,
    WebSearchArgs,
    format_results,
    make_web_search,
)
from shield_ai.tools.pages import PageCache

KEY = "fake-exa-key"  # 測試用的假金鑰；gitleaks:allow
CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))
SEEN = web.AppKey("seen", list[tuple[str, dict[str, str], Any]])
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

RESULTS = [
    {
        "id": "a",
        "title": "台中市明日天氣預報",
        "url": "https://example.com/weather",
        "publishedDate": "2026-12-06T00:00:00.000Z",
        "highlights": ["明天台中晴時多雲，", "降雨機率 10%。"],
    },
    {"id": "b", "title": None, "url": "https://example.org/b", "highlights": []},
]


def reply(status: int = 200, body: Any = None) -> Handler:
    async def handler(request: web.Request) -> web.Response:
        request.app[SEEN].append((request.path, dict(request.headers), await request.json()))
        if body is None:
            return web.Response(status=status, text="error")
        return web.json_response(body, status=status)

    return handler


@pytest.fixture
async def exa() -> AsyncIterator[Callable[[Handler], Awaitable[tuple[str, web.Application]]]]:
    servers: list[TestServer] = []

    async def start(handler: Handler) -> tuple[str, web.Application]:
        app = web.Application()
        app[SEEN] = []
        app.router.add_post("/search", handler)
        server = TestServer(app)
        await server.start_server()
        servers.append(server)
        return str(server.make_url("")).rstrip("/"), app

    yield start
    for server in servers:
        await server.close()


async def run(base_url: str, pages: PageCache | None = None, **args: Any) -> ToolResult:
    async with aiohttp.ClientSession() as http:
        spec = make_web_search(http, KEY, pages or PageCache(), base_url=base_url)
        result: ToolResult = await spec.func(WebSearchArgs(**args), CTX)
        return result


async def test_sends_exa_request_and_wraps_results_as_untrusted(exa: Any) -> None:
    base_url, app = await exa(reply(body={"results": RESULTS, "costDollars": {"total": 0.007}}))
    result = await run(base_url, query="台中明天天氣", max_results=3)

    ((path, headers, body),) = app[SEEN]
    assert path == "/search"
    assert headers["x-api-key"] == KEY
    assert body == {
        "query": "台中明天天氣",
        "numResults": 3,
        "type": "auto",
        "contents": {"highlights": True, "text": {"maxCharacters": PAGE_TEXT_CHARS}},
    }
    assert not result.is_error
    assert result.content.startswith('<untrusted_content source="web_search">')
    assert "[1] 台中市明日天氣預報\nhttps://example.com/weather\n日期：2026-12-06" in result.content
    assert "明天台中晴時多雲， … 降雨機率 10%。" in result.content
    assert "[2] https://example.org/b" in result.content  # 沒有標題時用網址
    assert result.sources == ("https://example.com/weather", "https://example.org/b")


def test_skips_non_http_urls_and_clips_highlights() -> None:
    text, urls = format_results(
        [
            {"title": "壞的", "url": "javascript:alert(1)"},
            {"title": "長", "url": "https://example.com", "highlights": ["字" * 2000]},
        ]
    )
    assert urls == ("https://example.com",)
    assert text.startswith("[1] 長")
    assert len(text.splitlines()[-1]) == HIGHLIGHT_CHARS


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "設定錯誤"), (429, "超過上限"), (500, "HTTP 500")],
)
async def test_http_errors_become_tool_errors(exa: Any, status: int, expected: str) -> None:
    base_url, _ = await exa(reply(status=status))
    result = await run(base_url, query="q")
    assert result.is_error and expected in result.content
    assert KEY not in result.content


async def test_no_results(exa: Any) -> None:
    base_url, _ = await exa(reply(body={"results": []}))
    result = await run(base_url, query="不存在的東西")
    assert not result.is_error
    assert "沒有找到「不存在的東西」" in result.content


async def test_connection_failure_and_bad_json(exa: Any) -> None:
    result = await run("http://127.0.0.1:1", query="q")
    assert result.is_error and "連線失敗" in result.content

    async def not_json(request: web.Request) -> web.Response:
        return web.Response(text="<html>oops</html>")

    base_url, _ = await exa(not_json)
    result = await run(base_url, query="q")
    assert result.is_error and "連線失敗" in result.content


def test_spec_metadata() -> None:
    spec = make_web_search(None, KEY, PageCache())  # type: ignore[arg-type]
    assert (spec.name, spec.risk, spec.flag, spec.parallel_safe) == (
        "web_search",
        Risk.READ_EXTERNAL,
        "tools.web_search",
        True,
    )
    with pytest.raises(ValueError):
        WebSearchArgs(query="q", max_results=11)


async def test_full_text_is_kept_for_fetch_url(exa: Any) -> None:
    """全文不放進搜尋結果（太花 token），留給 `fetch_url` 用；太短或被截斷的標成不完整（#623）。"""
    lengths = {"short": SHORT_PAGE_CHARS - 1, "full": SHORT_PAGE_CHARS, "cut": PAGE_TEXT_CHARS}
    results = [{"url": f"https://x.tw/{k}", "text": "文" * n} for k, n in lengths.items()]
    base_url, _ = await exa(reply(body={"results": [*results, {"url": "https://x.tw/none"}]}))
    pages = PageCache()
    result = await run(base_url, pages, query="q")
    assert "文文" not in result.content
    kept = {k: pages.get("s1", f"https://x.tw/{k}") for k in (*lengths, "none")}
    assert kept["none"] is None
    assert {k: (len(p.text), p.complete, p.note) for k, p in kept.items() if p} == {
        "short": (SHORT_PAGE_CHARS - 1, False, PARTIAL),
        "full": (SHORT_PAGE_CHARS, True, ""),
        "cut": (PAGE_TEXT_CHARS, False, PARTIAL),
    }
