"""訊息裡的連結：用本機測試伺服器代替外部網站，不打外部網路。"""

import threading
from collections.abc import AsyncIterator

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.agent.inbound import AttachmentRef, InboundMessage, Scope, UserRef
from shield_ai.inputs.attachments import Inputs
from shield_ai.inputs.files import CSV, MAX_FILES, TOO_MANY
from shield_ai.inputs.links import FETCH_FAILED, find_links
from shield_ai.safety import netguard
from shield_ai.safety.moderation.moderator import IMAGE_NOT_CONFIGURED
from shield_ai.tools.base import ToolContext
from shield_ai.tools.builtin import fetch_url
from shield_ai.tools.pages import PageCache

PAGES = {
    "/news": ("text/html", "<title>新聞</title><script>x()</script><p>內文</p>".encode()),
    "/data": ("text/csv", b"a,b\n1,2\n"),
    "/p.png": ("application/octet-stream", b"\x89PNG\r\n\x1a\n"),
}


@pytest.fixture(autouse=True)
def trust_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    original = netguard._is_public
    monkeypatch.setattr(netguard, "_is_public", lambda a: a == "127.0.0.1" or original(a))


@pytest.fixture
async def base() -> AsyncIterator[str]:
    async def serve(request: web.Request) -> web.Response:
        page = PAGES.get(request.path)
        if page is None:
            return web.Response(status=404)
        return web.Response(body=page[1], content_type=page[0])

    app = web.Application()
    app.router.add_get("/{name}", serve)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    yield f"http://127.0.0.1:{server.port}"
    await server.close()


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with netguard.create_session() as s:
        yield s


def _inbound(text: str, *refs: AttachmentRef) -> InboundMessage:
    return InboundMessage("discord", UserRef(1, "u"), Scope(channel_id=2), text, attachments=refs)


@pytest.mark.parametrize(
    ("text", "links"),
    [
        ("看 https://a.tw/x?y=1。還有 http://b.tw/，", ["https://a.tw/x?y=1", "http://b.tw/"]),
        (
            "<https://a.tw/x> [連結](https://b.tw/y) https://a.tw/x",
            ["https://a.tw/x", "https://b.tw/y"],
        ),
        ("ftp://a.tw/x 沒有網址", []),
        ("Https://a.tw/X 幫我整理", ["Https://a.tw/X"]),  # 手機鍵盤的句首大寫
        (
            "https://a.tw/Mercury_(planet) https://a.tw/Python_(程式語言)。https://a.tw/b(v=1).aspx",
            [
                "https://a.tw/Mercury_(planet)",
                "https://a.tw/Python_(程式語言)",
                "https://a.tw/b(v=1).aspx",
            ],
        ),
        ("[wiki](https://a.tw/M_(p))看這個", ["https://a.tw/M_(p)"]),
        (
            "(見 https://a.tw/x)看 https://b.tw/y(很重要) https://c.tw/z(沒有結尾",
            ["https://a.tw/x", "https://b.tw/y", "https://c.tw/z"],
        ),
    ],
)
def test_find_links(text: str, links: list[str]) -> None:
    assert find_links(text) == links


@pytest.mark.parametrize(
    "text",
    [
        "**https://a.tw/x_1**",
        "公告：**https://a.tw/x_1**請看",
        "||https://a.tw/x_1||",
        "~~https://a.tw/x_1~~",
        "__https://a.tw/x_1__",
        "*https://a.tw/x_1*",
        "看 https://a.tw/x_1… 謝謝",
        "https://a.tw/x_1——很好看",
    ],
)
def test_discord_markup_is_not_part_of_the_link(text: str) -> None:
    assert find_links(text) == ["https://a.tw/x_1"]


def test_trailing_underscore_without_markup_is_kept() -> None:
    assert find_links("看 https://a.tw/x_") == ["https://a.tw/x_"]


async def test_links_are_fetched_and_listed(base: str, session: aiohttp.ClientSession) -> None:
    inputs = Inputs(session)
    text = f"比較 {base}/news 和 {base}/data，還有 {base}/p.png {base}/missing"
    inbound = await inputs.prepare("s1", _inbound(text))
    page, csv, image, missing = (inputs.get("s1", i) for i in range(1, 5))
    assert page is not None and page.label == "網頁" and page.text == "# 新聞\n\n內文"
    assert csv is not None and csv.media_type == CSV and csv.text == "a,b\n1,2\n"
    assert image is not None and image.kind == "image" and image.url == f"{base}/p.png"
    assert missing is not None and missing.note == f"{FETCH_FAILED}（網站回應 HTTP 404）"
    assert f"[附件 1] {base}/news（網頁，" in inbound.text
    # 沒有圖片審查（moderator 是 None）時圖片不交給模型，頁尾註明（#127）
    assert inputs.unprocessed("s1") == (
        f"附件 3 未處理：{IMAGE_NOT_CONFIGURED}",
        f"附件 4 未處理：{FETCH_FAILED}（網站回應 HTTP 404）",
    )


async def test_blocked_by_netguard(session: aiohttp.ClientSession) -> None:
    inputs = Inputs(session)
    await inputs.prepare("s1", _inbound("http://10.0.0.1/admin"))
    file = inputs.get("s1", 1)
    assert file is not None and file.kind == "unsupported" and "內部" in file.note


async def test_links_count_toward_limit(base: str, session: aiohttp.ClientSession) -> None:
    refs = [AttachmentRef(id=1, filename="a.txt", size=10**9, url=f"{base}/x")] * MAX_FILES
    inputs = Inputs(session)
    await inputs.prepare("s1", _inbound(f"{base}/news", *refs))
    link = inputs.get("s1", MAX_FILES + 1)
    assert link is not None and link.name == f"{base}/news" and link.note == TOO_MANY


async def test_nothing_to_prepare(session: aiohttp.ClientSession) -> None:
    inputs = Inputs(session)
    inbound = _inbound("台中天氣？")
    assert await inputs.prepare("s1", inbound) is inbound
    assert inputs.get("s1", 1) is None and inputs.unprocessed("s1") == ()


async def test_large_pages_do_not_block_the_event_loop(
    base: str, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """8 MB 的網頁要好幾秒才轉得完：在別的執行緒做，這段時間 bot 還能回應其他人（#447）。"""
    threads: list[threading.Thread] = []
    original = fetch_url.html_to_text

    def record(html: str, url: str) -> fetch_url.HtmlPage:
        threads.append(threading.current_thread())
        return original(html, url)

    monkeypatch.setattr(fetch_url, "html_to_text", record)
    await Inputs(session).prepare("s1", _inbound(f"{base}/news"))
    args = fetch_url.FetchUrlArgs(url=f"{base}/news")
    ctx = ToolContext(
        session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2)
    )
    await fetch_url.make_fetch_url(session, PageCache()).func(args, ctx)
    assert len(threads) == 2
    assert threading.main_thread() not in threads
