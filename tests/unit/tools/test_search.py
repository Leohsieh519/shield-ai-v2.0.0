"""搜尋來源測試：本機 fake server，不打真實 API。"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from structlog.testing import capture_logs

from shield_ai.tools import search as search_module
from shield_ai.tools.search import (
    PAGE_TEXT_CHARS,
    SEARXNG_PAUSE_S,
    Hit,
    SearchError,
    exa_source,
    searxng_source,
)

KEY = "fake-exa-key"  # 測試用的假金鑰；gitleaks:allow
SEEN = web.AppKey("seen", list[tuple[str, dict[str, str], Any]])
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

RESULTS = [
    {
        "id": "a",
        "title": "台中市明日天氣預報",
        "url": "https://example.com/weather",
        "publishedDate": "2026-12-06T00:00:00.000Z",
        "highlights": ["明天台中晴時多雲，", "降雨機率 10%。"],
        "text": "全文",
    },
    {"id": "b", "title": None, "url": "https://example.org/b", "highlights": []},
    {"title": "壞的", "url": "javascript:alert(1)"},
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


async def search(base_url: str) -> list[Hit]:
    async with aiohttp.ClientSession() as http:
        return await exa_source(http, KEY, base_url=base_url)("台中明天天氣", 10)


async def test_exa_request_and_hits(exa: Any) -> None:
    base_url, app = await exa(reply(body={"results": RESULTS, "costDollars": {"total": 0.007}}))
    assert await search(base_url) == [
        Hit(
            "https://example.com/weather",
            "台中市明日天氣預報",
            "明天台中晴時多雲， … 降雨機率 10%。",
            "2026-12-06",
            "全文",
        ),
        Hit("https://example.org/b", "https://example.org/b"),  # 沒有標題時用網址
    ]
    ((path, headers, body),) = app[SEEN]
    assert path == "/search"
    assert headers["x-api-key"] == KEY
    assert body == {
        "query": "台中明天天氣",
        "numResults": 10,
        "type": "auto",
        "userLocation": "TW",
        "contents": {"highlights": True, "text": {"maxCharacters": PAGE_TEXT_CHARS}},
    }


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, "設定錯誤"), (429, "超過上限"), (500, "HTTP 500")],
)
async def test_http_errors(exa: Any, status: int, expected: str) -> None:
    base_url, _ = await exa(reply(status=status))
    with pytest.raises(SearchError, match=expected) as error:
        await search(base_url)
    assert KEY not in str(error.value)


async def test_connection_failure_and_bad_json(exa: Any) -> None:
    with pytest.raises(SearchError, match="連線失敗"):
        await search("http://127.0.0.1:1")

    async def not_json(request: web.Request) -> web.Response:
        return web.Response(text="<html>oops</html>")

    base_url, _ = await exa(not_json)
    with pytest.raises(SearchError, match="連線失敗"):
        await search(base_url)


async def test_no_results(exa: Any) -> None:
    base_url, _ = await exa(reply(body={"results": []}))
    assert await search(base_url) == []


FOUND = {
    "results": [
        {
            "url": "https://example.com/a",
            "title": "標題",
            "content": "摘要",
            "publishedDate": "2026-12-06T00:00:00",
        },
        {"url": "https://example.org/b", "title": "", "content": None, "publishedDate": None},
        {"url": "javascript:alert(1)", "title": "壞的"},
        {"url": "https://example.com:abc/", "title": "格式錯誤"},
        {"title": "沒有網址"},
        {"url": "https://example.net/c", "title": "第三筆"},
    ],
    "unresponsive_engines": [["duckduckgo", "CAPTCHA"]],
}


class Searx:
    """假的 SearXNG；`reply` 是狀態碼、JSON（可以依搜尋網站分開），或不是 JSON 的文字。"""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.seen: list[tuple[str, str, dict[str, str]]] = []
        self.busy = self.most = 0
        self.url = ""

    async def handle(self, request: web.Request) -> web.Response:
        self.seen.append((request.host, request.path, dict(request.query)))
        self.busy += 1
        self.most = max(self.most, self.busy)
        await asyncio.sleep(0.01)
        self.busy -= 1
        if isinstance(self.reply, int):
            return web.Response(status=self.reply)
        if isinstance(self.reply, str):
            return web.Response(text=self.reply)
        return web.json_response(self.reply.get(request.query["engines"], self.reply))


@pytest.fixture
async def searx() -> AsyncIterator[Searx]:
    fake = Searx(FOUND)
    app = web.Application()
    app.router.add_get("/search", fake.handle)
    async with TestServer(app) as server:
        fake.url = str(server.make_url(""))
        yield fake


async def test_searxng_request_and_hits(searx: Searx) -> None:
    async with aiohttp.ClientSession() as http:
        assert await searxng_source(http, searx.url)("台中天氣", 2) == [
            Hit("https://example.com/a", "標題", "摘要", "2026-12-06"),
            Hit("https://example.org/b", "https://example.org/b"),
        ]
    ((_, path, query),) = searx.seen
    assert (path, query) == (
        "/search",
        {"q": "台中天氣", "format": "json", "engines": "yahoo", "language": "all"},
    )


async def test_malformed_urls_are_left_out(searx: Searx, exa: Any) -> None:
    """一個壞的網址不能讓其他結果也不見：`web_search` 之後要讀每個網址的網域。"""
    async with aiohttp.ClientSession() as http:
        found = await searxng_source(http, searx.url)("台中天氣", 10)
    assert [hit.url[-1] for hit in found] == ["a", "b", "c"]
    bad = [{"url": "https://example.com:abc/"}, {"url": "https://[bad/"}]
    base_url, _ = await exa(reply(body={"results": [*bad, *RESULTS]}))
    assert len(await search(base_url)) == 2


async def test_searxng_through_a_proxy(searx: Searx) -> None:
    """位址只有私人網路裡才解析得到，由 proxy 去連。"""
    async with aiohttp.ClientSession() as http:
        source = searxng_source(http, "http://search.invalid:8080", proxy=searx.url)
        assert len(await source("q", 10)) == 3
    assert searx.seen[0][:2] == ("search.invalid", "/search")


@pytest.mark.parametrize(
    "reply",
    [500, "<html>oops</html>", {"results": [], "unresponsive_engines": [["ddg", "CAPTCHA"]]}],
)
async def test_searxng_pauses_after_a_failure(searx: Searx, reply: Any) -> None:
    now = 100.0
    async with aiohttp.ClientSession() as http:
        source = searxng_source(http, searx.url, clock=lambda: now)
        searx.reply = reply
        for _ in range(2):
            with pytest.raises(SearchError, match="請稍後再試"):
                await source("q", 10)
        # 連不到就不再問另一個；第二次沒有真的去問
        assert len(searx.seen) == (2 if isinstance(reply, dict) else 1)
        searx.reply = FOUND
        now += SEARXNG_PAUSE_S
        assert len(await source("q", 10)) == 3


async def test_duckduckgo_only_when_yahoo_has_nothing(searx: Searx) -> None:
    blocked = {"results": [], "unresponsive_engines": [["yahoo", "Suspended"]]}
    for yahoo in (blocked, {"results": []}):
        searx.seen.clear()
        searx.reply = {"yahoo": yahoo, "duckduckgo": FOUND}
        async with aiohttp.ClientSession() as http:
            assert len(await searxng_source(http, searx.url)("q", 10)) == 3
        # Yahoo 指定 zh-TW 會變成只找簡體中文的網頁（#657）
        assert [(query["engines"], query["language"]) for *_, query in searx.seen] == [
            ("yahoo", "all"),
            ("duckduckgo", "zh-TW"),
        ]


async def test_only_the_blocked_engine_is_paused(searx: Searx) -> None:
    """Yahoo 剛好沒有結果、DuckDuckGo 又擋掉時，下一次搜尋還是先問 Yahoo。"""
    now = 100.0
    captcha = {"results": [], "unresponsive_engines": [["duckduckgo", "CAPTCHA"]]}
    searx.reply = {"yahoo": {"results": []}, "duckduckgo": captcha}
    async with aiohttp.ClientSession() as http:
        source = searxng_source(http, searx.url, clock=lambda: now)
        for _ in range(2):
            with pytest.raises(SearchError):
                await source("q", 10)
        searx.reply["yahoo"] = FOUND
        assert len(await source("q", 10)) == 3
        asked = [query["engines"] for *_, query in searx.seen]
        assert asked == ["yahoo", "duckduckgo", "yahoo", "yahoo"]
        searx.reply["yahoo"] = {"results": []}
        now += SEARXNG_PAUSE_S
        with pytest.raises(SearchError):
            await source("q", 10)
    assert searx.seen[-1][2]["engines"] == "duckduckgo"


async def test_searxng_without_results_is_not_a_failure(searx: Searx) -> None:
    searx.reply = {"results": [], "unresponsive_engines": []}
    async with aiohttp.ClientSession() as http:
        source = searxng_source(http, searx.url)
        assert await source("q", 10) == await source("q", 10) == []


async def test_searxng_timeout_and_unreachable(
    searx: Searx, monkeypatch: pytest.MonkeyPatch
) -> None:
    with capture_logs() as logs:
        async with aiohttp.ClientSession() as http:
            with pytest.raises(SearchError, match="連線失敗"):
                await searxng_source(http, "http://127.0.0.1:1")("秘密的關鍵字", 10)
            monkeypatch.setattr(search_module, "SEARXNG_TIMEOUT_S", 0.001)
            with pytest.raises(SearchError, match="連線失敗"):
                await searxng_source(http, searx.url)("秘密的關鍵字", 10)
    assert [entry["event"] for entry in logs] == ["searxng_failed"] * 2
    assert "秘密的關鍵字" not in str(logs) and "127.0.0.1" not in str(logs)


async def test_searxng_asks_one_at_a_time(searx: Searx) -> None:
    async with aiohttp.ClientSession() as http:
        source = searxng_source(http, searx.url)
        await asyncio.gather(*(source(f"q{n}", 10) for n in range(3)))
    assert (len(searx.seen), searx.most) == (3, 1)
