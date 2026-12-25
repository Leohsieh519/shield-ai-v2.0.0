"""搜尋來源測試：本機 fake Exa server，不打真實 API。"""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.tools.search import PAGE_TEXT_CHARS, Hit, SearchError, exa_source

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
