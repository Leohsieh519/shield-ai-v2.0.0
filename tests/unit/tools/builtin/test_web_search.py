"""web_search 測試：假的搜尋來源，網頁用本機測試伺服器，不打外部網路。"""

import asyncio
from collections.abc import AsyncIterator

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.safety import netguard
from shield_ai.tools.base import Risk, ToolContext, ToolResult
from shield_ai.tools.builtin import web_search
from shield_ai.tools.builtin.fetch_url import FetchUrlArgs, make_fetch_url
from shield_ai.tools.builtin.web_search import (
    PARTIAL,
    RESULT_CHARS,
    WebSearchArgs,
    make_web_search,
)
from shield_ai.tools.pages import Page, PageCache
from shield_ai.tools.search import Hit, SearchError, SearchSource

CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))
FILLER = "今天天氣很好，大家一起出門散步。" * 20


class Site:
    """`/ok/…` 是長網頁，`/blocked/…` 擋掉，`/slow/…` 很慢；每個網站用不同的 127.0.0.x。"""

    def __init__(self) -> None:
        self.hits: list[str] = []
        self.port = 0

    async def handle(self, request: web.Request) -> web.Response:
        self.hits.append(request.path)
        kind = request.match_info["kind"]
        if kind == "blocked":
            return web.Response(status=403)
        if kind == "moved":
            raise web.HTTPFound(self.url("ok/0"))
        if kind == "slow":
            await asyncio.sleep(5)
        if kind == "short":
            return web.Response(text="<p>請開啟 JavaScript</p>", content_type="text/html")
        body = f"<p>{FILLER}</p>" * 20 + f"<h2>答案</h2><p>柯基犬{request.path}</p>"
        return web.Response(text=f"<h1>標題</h1>{body}", content_type="text/html")

    def url(self, path: str, host: str = "") -> str:
        """`host` 不同就算不同的網站。"""
        return f"http://{host or path.replace('/', '-')}.test:{self.port}/{path}"

    def hit(self, path: str, host: str = "", text: str = "") -> Hit:
        return Hit(self.url(path, host), f"標題 {path}", f"摘要 {path}", "2026-12-06", text)


@pytest.fixture
async def site() -> AsyncIterator[Site]:
    handler = Site()
    app = web.Application()
    app.router.add_get("/{kind}/{name}", handler.handle)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    handler.port = server.port or 0
    yield handler
    await server.close()


@pytest.fixture
async def session(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[aiohttp.ClientSession]:
    """`*.test` 都指到本機測試伺服器。"""

    async def resolve(
        self: object, host: str, port: int = 0, family: int = 0
    ) -> list[dict[str, object]]:
        return [
            {
                "hostname": host,
                "host": "127.0.0.1",
                "port": port,
                "family": 2,
                "proto": 0,
                "flags": 0,
            }
        ]

    monkeypatch.setattr(netguard._GuardedResolver, "resolve", resolve)
    async with netguard.create_session() as s:
        yield s


def source(*hits: Hit) -> SearchSource:
    async def search(query: str, count: int) -> list[Hit]:
        assert count == 10
        return list(hits)

    return search


async def run(
    session: aiohttp.ClientSession, *hits: Hit, pages: PageCache | None = None
) -> ToolResult:
    spec = make_web_search(source(*hits), session, pages or PageCache())
    result: ToolResult = await spec.func(WebSearchArgs(query="柯基犬"), CTX)
    return result


async def test_reads_the_first_pages_and_gives_relevant_passages(
    session: aiohttp.ClientSession, site: Site
) -> None:
    hits = [site.hit(f"ok/{n}") for n in range(8)]
    result = await run(session, *hits)
    assert result.content.startswith('<untrusted_content source="web_search">')
    for index, hit in enumerate(hits[:5], start=1):
        assert f"[{index}] {hit.title}\n{hit.url}\n日期：2026-12-06\n〔開頭〕" in result.content
        assert f"柯基犬/ok/{index - 1}" in result.content  # 答案在 6000 字以後
    assert result.sources == tuple(hit.url for hit in hits[:5])
    assert result.seen == tuple(hit.url for hit in hits[5:])
    assert sorted(site.hits) == [f"/ok/{n}" for n in range(5)]  # 夠了就不多開
    others = result.content.split("其他結果")[1]
    assert f"- 標題 ok/5：{hits[5].url}\n  摘要 ok/5" in others and "打不開" not in others
    assert len(result.content) < RESULT_CHARS + 1000


async def test_replaces_pages_that_cannot_be_read(
    session: aiohttp.ClientSession, site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_search, "PAGE_TIMEOUT_S", 0.5)
    bad = [site.hit("blocked/1"), site.hit("short/1"), site.hit("slow/1")]
    good = [site.hit(f"ok/{n}") for n in range(5)]
    result = await run(session, *bad, *good)
    assert result.sources == tuple(hit.url for hit in good)
    others = result.content.split("其他結果")[1]
    assert all(f"- （打不開）{hit.title}" in others for hit in bad)


async def test_same_article_counts_once(session: aiohttp.ClientSession, site: Site) -> None:
    """短網址和正式網址都在結果裡時會重導到同一頁，要換下一個網站（#626）。"""
    hits = [site.hit("ok/0"), site.hit("moved/0"), *(site.hit(f"ok/{n}") for n in range(1, 6))]
    result = await run(session, *hits)
    assert len(result.sources) == 5 and len(set(result.sources) & {h.url for h in hits[:2]}) == 1
    assert result.content.count("柯基犬/ok/0") == 1
    shown = [hit.url for hit in hits[:2] if hit.url in result.content]
    assert len(shown) == 1  # 另一個網址不用再列出來


async def test_at_most_two_pages_per_site(session: aiohttp.ClientSession, site: Site) -> None:
    same = [site.hit(f"ok/{n}", host) for n, host in enumerate(("news", "www.news", "news"))]
    result = await run(session, *same, site.hit("ok/9"))
    assert result.sources == (same[0].url, same[1].url, site.url("ok/9"))


async def test_uses_text_from_the_source_when_a_page_is_blocked(
    session: aiohttp.ClientSession, site: Site
) -> None:
    pages = PageCache()
    unread = site.hit("ok/7", text="沒打開的全文" * 100)
    stored = [site.hit(f"blocked/{n}", text=f"搜尋服務給的全文 {n}。" * 100) for n in range(5)]
    result = await run(session, *stored, unread, pages=pages)
    assert result.sources == tuple(hit.url for hit in stored)
    assert "搜尋服務給的全文 4。" in result.content and f"（{PARTIAL}）" in result.content
    # 沒打開的只留著，`fetch_url` 抓不到時用（#623）
    assert "沒打開的全文" not in result.content
    assert pages.get("s1", unread.url) == Page(unread.url, unread.text, PARTIAL, fetched=False)


async def test_same_page_is_opened_once_per_turn(
    session: aiohttp.ClientSession, site: Site
) -> None:
    pages, hit = PageCache(), site.hit("ok/1")
    await asyncio.gather(run(session, hit, pages=pages), run(session, hit, pages=pages))
    await make_fetch_url(session, pages).func(FetchUrlArgs(url=hit.url), CTX)
    assert site.hits == ["/ok/1"]


async def test_nothing_relevant_shows_the_snippet(
    session: aiohttp.ClientSession, site: Site
) -> None:
    hits = [site.hit(f"ok/{n}") for n in range(1, 4)]
    spec = make_web_search(source(*hits), session, PageCache())
    result = await spec.func(WebSearchArgs(query="量子電腦"), CTX)
    assert "〔摘要〕\n摘要 ok/1\n\n〔開頭〕\n# 標題" in result.content


async def test_all_pages_unreadable_still_lists_results(
    session: aiohttp.ClientSession, site: Site
) -> None:
    hit = site.hit("blocked/1")
    result = await run(session, hit)
    assert not result.is_error and "摘要 blocked/1" in result.content
    assert (result.sources, result.seen) == ((), (hit.url,))


async def test_no_results_and_errors(session: aiohttp.ClientSession) -> None:
    result = await run(session)
    assert not result.is_error and "沒有找到「柯基犬」" in result.content

    async def broken(query: str, count: int) -> list[Hit]:
        raise SearchError("搜尋服務連線失敗")

    spec = make_web_search(broken, session, PageCache())
    result = await spec.func(WebSearchArgs(query="q"), CTX)
    assert result.is_error and result.content == "搜尋服務連線失敗"


def test_spec_metadata() -> None:
    spec = make_web_search(source(), None, PageCache())  # type: ignore[arg-type]
    assert (spec.name, spec.risk, spec.flag, spec.parallel_safe) == (
        "web_search",
        Risk.READ_EXTERNAL,
        "tools.web_search",
        True,
    )
