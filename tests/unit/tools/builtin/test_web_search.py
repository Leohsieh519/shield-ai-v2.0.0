"""web_search 測試：假的搜尋來源，網頁用本機測試伺服器，不打外部網路。"""

import asyncio
import dataclasses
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
from shield_ai.tools.sites import BLOCKED_NOTE, SiteOrder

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


async def test_leaves_pasted_links_to_fetch_url(session: aiohttp.ClientSession, site: Site) -> None:
    """#691：使用者貼的連結要審查，搜尋找到時不打開，也不留搜尋服務給的全文。"""
    hits = [site.hit(f"ok/{n}") for n in range(3)]
    hits[0] = dataclasses.replace(hits[0], text="全文" * 500)
    pages = PageCache()
    spec = make_web_search(
        source(*hits), session, pages, pasted=lambda s, url: (s, url) == ("s1", hits[0].url)
    )
    result = await spec.func(WebSearchArgs(query="柯基犬"), CTX)
    assert result.sources == (hits[1].url, hits[2].url) and "全文全文" not in result.content
    assert hits[0].url in result.content.split("其他結果")[1]
    assert sorted(site.hits) == ["/ok/1", "/ok/2"] and pages.get("s1", hits[0].url) is None
    assert pages.searched("s1", hits[1].url) and not pages.searched("s2", hits[1].url)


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


class Backup:
    """備用來源；記下被問了幾次。`hits` 是 None 時失敗。"""

    def __init__(self, *hits: Hit, broken: bool = False) -> None:
        self.hits = hits
        self.broken = broken
        self.asked = 0

    async def __call__(self, query: str, count: int) -> list[Hit]:
        self.asked += 1
        if self.broken:
            raise SearchError("備用也失敗")
        return list(self.hits)


async def with_backup(
    session: aiohttp.ClientSession, main: SearchSource, backup: Backup
) -> ToolResult:
    spec = make_web_search(main, session, PageCache(), backup=backup)
    result: ToolResult = await spec.func(WebSearchArgs(query="柯基犬"), CTX)
    return result


async def fail(query: str, count: int) -> list[Hit]:
    raise SearchError("主力失敗")


async def test_backup_not_asked_when_the_main_source_is_enough(
    session: aiohttp.ClientSession, site: Site
) -> None:
    backup = Backup(site.hit("ok/9"))
    hits = [site.hit(f"ok/{n}") for n in range(3)] + [site.hit(f"blocked/{n}") for n in range(2)]
    result = await with_backup(session, source(*hits), backup)
    assert (backup.asked, len(result.sources)) == (0, 3)


async def test_backup_used_when_the_main_source_fails(
    session: aiohttp.ClientSession, site: Site
) -> None:
    hit = site.hit("ok/9")
    result = await with_backup(session, fail, Backup(hit))
    assert not result.is_error and result.sources == (hit.url,)
    result = await with_backup(session, fail, Backup(broken=True))
    assert result.is_error and result.content == "備用也失敗"


async def test_backup_adds_to_few_results(session: aiohttp.ClientSession, site: Site) -> None:
    first, second = site.hit("ok/1"), site.hit("ok/2")
    result = await with_backup(session, source(first), Backup(second, first))
    assert result.sources == (second.url, first.url)
    result = await with_backup(session, source(first), Backup(broken=True))
    assert result.sources == (first.url,)  # 備用失敗時用現有的


async def test_backup_fills_in_unreadable_pages(session: aiohttp.ClientSession, site: Site) -> None:
    """同一個網址打不開時用備用來源附的全文，讀過的不重開，合計還是 5 頁。"""
    main = [site.hit("ok/1"), *(site.hit(f"blocked/{n}") for n in range(5))]
    stored = [site.hit(f"blocked/{n}", text=f"柯基犬的全文 {n}。" * 100) for n in range(2)]
    backup = Backup(*stored, *(site.hit(f"ok/{n}") for n in range(1, 7)))
    result = await with_backup(session, source(*main), backup)
    assert backup.asked == 1
    want = ["ok/1", "blocked/0", "blocked/1", "ok/2", "ok/3"]
    assert sorted(result.sources) == sorted(site.url(path) for path in want)
    assert result.content.count(PARTIAL) == 2 and site.hits.count("/ok/1") == 1
    assert site.hits.count("/blocked/4") == 1
    result = await with_backup(session, source(*main), Backup(broken=True))
    assert not result.is_error and result.sources == (main[0].url,)


async def test_backup_can_go_first(session: aiohttp.ClientSession, site: Site) -> None:
    main, backup = Backup(site.hit("ok/1")), Backup(*(site.hit(f"ok/{n}") for n in range(2, 8)))
    first = True

    async def backup_first() -> bool:
        return first

    spec = make_web_search(main, session, PageCache(), backup=backup, backup_first=backup_first)
    args = WebSearchArgs(query="柯基犬")
    result = await spec.func(args, CTX)
    assert (main.asked, backup.asked, result.is_error) == (0, 1, False)
    # 對調後原本的主力變成備用
    backup.broken = True
    assert (await spec.func(args, CTX)).sources == (site.hit("ok/1").url,)
    # 不用重啟就能換回來
    first, main.asked, backup.asked = False, 0, 0
    await spec.func(args, CTX)
    assert (main.asked, backup.asked) == (1, 1)


async def test_backup_skipped_when_time_is_short(
    session: aiohttp.ClientSession, site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_search, "READ_TIMEOUT_S", 0)
    backup = Backup(site.hit("ok/9"))
    result = await with_backup(
        session, source(*(site.hit(f"blocked/{n}") for n in range(5))), backup
    )
    assert (backup.asked, result.sources) == (0, ())


ORDER = SiteOrder(
    first=("first.test",), later=("later.test",), last=("last.test",), blocked=("blocked.test",)
)


async def ordered(
    session: aiohttp.ClientSession,
    main: SearchSource,
    backup: SearchSource | None = None,
    all_sites: bool = False,
) -> ToolResult:
    async def order() -> SiteOrder:
        return ORDER

    spec = make_web_search(main, session, PageCache(), backup=backup, site_order=order)
    args = WebSearchArgs(query="柯基犬", all_sites=all_sites)
    result: ToolResult = await spec.func(args, CTX)
    return result


async def test_sites_are_read_in_the_configured_order(
    session: aiohttp.ClientSession, site: Site
) -> None:
    last, later, blocked = (site.hit("ok/1", t) for t in ("last", "later", "blocked"))
    plain = [site.hit(f"ok/{n}") for n in range(2, 5)]
    first = site.hit("ok/5", "www.first")
    result = await ordered(session, source(last, later, blocked, *plain, first))
    assert result.sources == tuple(h.url for h in (first, *plain, later))
    assert result.seen == (last.url,)  # 夠了就只列標題
    assert "blocked.test" not in result.content


async def test_last_sites_only_fill_up_to_three_pages(
    session: aiohttp.ClientSession, site: Site
) -> None:
    last = [site.hit(f"ok/{n}", f"{n}.last") for n in range(1, 6)]
    plain, extra = site.hit("ok/6"), site.hit("ok/7")
    backup = Backup(extra)
    result = await ordered(session, source(*last, plain), backup)
    # 結果有 6 筆，但排在最後的不算，所以先問備用來源
    assert backup.asked == 1
    assert result.sources == (extra.url, plain.url, last[0].url)


async def test_blocked_sites_only_when_asked_for(
    session: aiohttp.ClientSession, site: Site
) -> None:
    blocked = site.hit("ok/1", "blocked")
    result = await ordered(session, source(blocked), Backup(blocked))
    assert "不使用的來源" in result.content and blocked.url not in result.content
    assert (result.sources, site.hits) == ((), [])
    result = await ordered(session, source(blocked), all_sites=True)
    assert result.sources == (blocked.url,) and BLOCKED_NOTE in result.content


async def test_fetching_a_blocked_site_says_so(session: aiohttp.ClientSession, site: Site) -> None:
    async def order() -> SiteOrder:
        return ORDER

    fetch = make_fetch_url(session, PageCache(), order)
    result = await fetch.func(FetchUrlArgs(url=site.url("ok/1", "blocked")), CTX)
    assert not result.is_error and BLOCKED_NOTE in result.content
    result = await fetch.func(FetchUrlArgs(url=site.url("ok/2")), CTX)
    assert BLOCKED_NOTE not in result.content


def test_spec_metadata() -> None:
    spec = make_web_search(source(), None, PageCache())  # type: ignore[arg-type]
    assert (spec.name, spec.risk, spec.flag, spec.parallel_safe) == (
        "web_search",
        Risk.READ_EXTERNAL,
        "tools.web_search",
        True,
    )
