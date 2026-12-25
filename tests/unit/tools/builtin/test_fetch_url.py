"""fetch_url 測試：用本機測試伺服器，不打外部網路。"""

import dataclasses
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.safety import netguard
from shield_ai.tools.base import Risk, ToolContext, ToolResult
from shield_ai.tools.builtin.fetch_url import (
    FetchUrlArgs,
    decode_text,
    html_to_text,
    make_fetch_url,
)
from shield_ai.tools.pages import MAX_TOTAL_CHARS, Page, PageCache
from shield_ai.tools.passages import PAGE_CHARS

CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))
PDF = "application/pdf"
LONG_PARAGRAPH = "這是一段夠長的正文內容，用來讓頁面不會被判斷成文字太少。" * 10


@pytest.fixture(autouse=True)
def trust_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """把 127.0.0.1 當成公開位址，才能對本機測試伺服器測試工具本身。"""
    original = netguard._is_public
    monkeypatch.setattr(netguard, "_is_public", lambda a: a == "127.0.0.1" or original(a))


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with netguard.create_session() as s:
        yield s


def _reply(**kwargs: Any) -> Callable[[web.Request], Any]:
    async def handler(_: web.Request) -> web.Response:
        return web.Response(**kwargs)

    return handler


@pytest.fixture
async def server() -> AsyncIterator[Callable[[dict[str, Any]], Any]]:
    servers: list[TestServer] = []

    async def start(routes: dict[str, Any]) -> str:
        app = web.Application()
        for path, handler in routes.items():
            app.router.add_get(path, handler)
        srv = TestServer(app, host="127.0.0.1")
        await srv.start_server()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.port}"

    yield start
    for srv in servers:
        await srv.close()


async def _call(
    session: aiohttp.ClientSession, url: str, offset: int = 0, pages: PageCache | None = None
) -> ToolResult:
    spec = make_fetch_url(session, pages or PageCache())
    return await spec.func(FetchUrlArgs(url=url, offset=offset), CTX)


def test_spec() -> None:
    spec = make_fetch_url(None, PageCache())  # type: ignore[arg-type]
    assert spec.name == "fetch_url"
    assert spec.risk is Risk.READ_EXTERNAL
    assert spec.flag == "tools.fetch_url"
    assert spec.parallel_safe


def test_html_to_text() -> None:
    html = """<!doctype html><html><head><title> 測試 頁面 </title>
    <style>body{color:red}</style><script>alert('x')</script></head>
    <body><h1>標題</h1><p>第一段   有空白</p><p>第二段<br>換行</p>
    <noscript>請開 JS</noscript><ul><li>甲</li><li>乙 &amp; 丙</li></ul></body></html>"""
    title, text, *_ = html_to_text(html)
    assert title == "測試 頁面"
    assert text == "# 標題\n\n第一段 有空白\n\n第二段\n換行\n\n甲\n\n乙 & 丙"
    assert "alert" not in text and "color" not in text and "JS" not in text


async def test_html_page_is_wrapped_as_untrusted(
    session: aiohttp.ClientSession, server: Any
) -> None:
    async def hop(_: web.Request) -> web.Response:
        raise web.HTTPFound("/page")

    html = f"<html><head><title>新聞</title></head><body><p>{LONG_PARAGRAPH}</p></body></html>"
    base = await server({"/": hop, "/page": _reply(text=html, content_type="text/html")})
    result = await _call(session, f"{base}/")
    assert not result.is_error
    assert result.content.startswith(f'<untrusted_content source="{base}/page">')
    assert "# 新聞" in result.content
    assert LONG_PARAGRAPH in result.content
    assert result.sources == (f"{base}/page",)
    assert "JavaScript 顯示內容" not in result.content


async def test_plain_text_and_json_returned_as_is(
    session: aiohttp.ClientSession, server: Any
) -> None:
    base = await server(
        {
            "/t": _reply(text="  縮排\n保留", content_type="text/plain"),
            "/j": _reply(text='{"a": 1}', content_type="application/json"),
        }
    )
    assert "\n  縮排\n保留\n" in (await _call(session, f"{base}/t")).content
    assert '\n{"a": 1}\n' in (await _call(session, f"{base}/j")).content


@pytest.mark.parametrize("content_type", ["application/rss+xml", "application/ld+json"])
async def test_structured_text_types(
    session: aiohttp.ClientSession, server: Any, content_type: str
) -> None:
    """RSS、JSON-LD 的類型不是 `application/xml`、`application/json`，但一樣是文字。"""
    base = await server({"/": _reply(text="<rss>新聞</rss>", content_type=content_type)})
    result = await _call(session, f"{base}/")
    assert not result.is_error
    assert "<rss>新聞</rss>" in result.content


@pytest.mark.parametrize("content_type", ["image/png", "image/svg+xml", "video/mp4"])
async def test_unsupported_content_type(
    session: aiohttp.ClientSession, server: Any, content_type: str
) -> None:
    base = await server({"/": _reply(body=b"%PDF-1.7", content_type=content_type)})
    result = await _call(session, f"{base}/")
    assert result.is_error
    assert content_type in result.content


async def test_long_text_is_paged_by_offset(session: aiohttp.ClientSession, server: Any) -> None:
    text = "".join(str(i % 10) for i in range(PAGE_CHARS * 2 + 500))
    base = await server({"/": _reply(text=text, content_type="text/plain")})

    first = await _call(session, f"{base}/")
    assert text[:PAGE_CHARS] in first.content
    assert f"offset={PAGE_CHARS}" in first.content

    second = await _call(session, f"{base}/", offset=PAGE_CHARS)
    assert text[PAGE_CHARS : PAGE_CHARS * 2] in second.content
    assert f"offset={PAGE_CHARS * 2}" in second.content

    last = await _call(session, f"{base}/", offset=PAGE_CHARS * 2)
    assert text[PAGE_CHARS * 2 :] in last.content
    assert "offset=" not in last.content

    beyond = await _call(session, f"{base}/", offset=len(text) + 1)
    assert beyond.is_error


async def test_thin_html_hints_javascript(session: aiohttp.ClientSession, server: Any) -> None:
    html = '<html><body><div id="app"></div><script src="/app.js"></script></body></html>'
    base = await server({"/": _reply(text=html, content_type="text/html")})
    result = await _call(session, f"{base}/")
    assert not result.is_error
    assert "JavaScript" in result.content


async def test_big5_page_decoded(session: aiohttp.ClientSession, server: Any) -> None:
    html = f'<html><head><meta charset="big5"></head><body><p>{LONG_PARAGRAPH}</p></body></html>'
    base = await server({"/": _reply(body=html.encode("big5"), content_type="text/html")})
    result = await _call(session, f"{base}/")
    assert LONG_PARAGRAPH in result.content


@pytest.mark.parametrize(
    ("text", "meta", "encoding"),
    [
        ("宏碁電腦", '<meta charset="big5">', "cp950"),  # Python 的 big5 沒有「碁」
        ("朱镕基", '<meta charset="GB2312">', "gbk"),
        ("台灣的舊網站", "", "cp950"),  # 沒有在網頁裡宣告編碼
        ("简体中文的网页，请大家阅读，这是我们的公告。", "", "gbk"),
        ("これは日本語のページです。お知らせをご覧ください。", "", "cp932"),
        ("一般網頁", "", "utf-8"),
    ],
)
def test_legacy_encodings_decoded(text: str, meta: str, encoding: str) -> None:
    html = f"{meta}<p>{text}</p>"
    assert decode_text(html.encode(encoding)) == html


@pytest.mark.parametrize(("status", "hint"), [(404, False), (403, True), (503, True)])
async def test_http_errors_become_error_results(
    session: aiohttp.ClientSession, server: Any, status: int, hint: bool
) -> None:
    base = await server({"/": _reply(status=status, text="no")})
    result = await _call(session, f"{base}/")
    assert result.is_error
    assert str(status) in result.content
    assert ("擋掉" in result.content) is hint


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.1/",  # netguard 擋下
        "http://127.0.0.1:1/",  # 連線被拒（aiohttp.ClientError）
        "not a url",
        "ftp://example.com/",
    ],
)
async def test_fetch_failures_become_error_results(
    session: aiohttp.ClientSession, url: str
) -> None:
    result = await _call(session, url)
    assert result.is_error
    assert "untrusted_content" not in result.content


def test_svg_titles_are_not_the_page_title() -> None:
    html = (
        "<title>公告</title><svg><title>搜尋圖示</title><path/></svg>"
        "<svg><title>選單</title></svg><p>內文</p>"
    )
    assert html_to_text(html)[:2] == ("公告", "內文")


def test_pre_keeps_indentation() -> None:
    html = (
        "<p>範例   程式</p>"
        "<pre><code>def f(x):\n    if x:\n\t<b>return</b>  1</code></pre><p>完</p>"
    )
    assert html_to_text(html)[1] == ("範例 程式\n\ndef f(x):\n    if x:\n    return  1\n\n完")


@pytest.mark.parametrize(
    "html",
    [
        "<table>\n<tr>\n<th>公司</th>\n<th>去年</th>\n<th>今年</th>\n</tr>\n"
        "<tr>\n<td>甲</td>\n<td></td>\n<td><p>300\n元</p></td>\n</tr>\n</table>",
        "<table><tr><th>公司<th>去年<th>今年<tr><td>甲<td><td>300 元",  # 省略結尾標籤
    ],
)
def test_table_rows_keep_empty_cells(html: str) -> None:
    lines = [line for line in html_to_text(html)[1].splitlines() if line]
    assert lines == ["公司 | 去年 | 今年", "甲 | | 300 元"]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        (
            "<tr><th>日期<th>場次<th>地點<tr><td rowspan=2>12/25<td>上午<td>台北"
            "<tr><td>下午<td>台中<tr><td>12/26<td>上午<td>高雄",
            "日期 | 場次 | 地點\n12/25 | 上午 | 台北\n12/25 | 下午 | 台中\n12/26 | 上午 | 高雄",
        ),
        (
            '<tr><th rowspan="2">品名<th colspan="2">價格<th rowspan="2">備註<tr><th>大<th>小'
            "<tr><td>茶<td>40<td>30<td>無",
            "品名 | 價格 | | 備註\n品名 | 大 | 小 | 備註\n茶 | 40 | 30 | 無",
        ),
        ("<tr><td colspan=2>標題<tr><td>甲<td>乙", "標題\n甲 | 乙"),
        ("<tr><td rowspan=0>甲<td colspan=x>乙<tr><td>丙", "甲 | 乙\n丙"),  # 寫錯的當成沒有合併
        (f"<tr><td rowspan=2>{'長' * 200}<td>甲<tr><td>乙", f"{'長' * 200} | 甲\n| 乙"),
    ],
)
def test_merged_cells_keep_columns_aligned(rows: str, expected: str) -> None:
    text = html_to_text(f"<table>{rows}</table>")[1]
    assert [line for line in text.split("\n") if line] == expected.split("\n")


BODY = "<p>" + "正文" * 300 + "</p>"


@pytest.mark.parametrize(
    ("html", "kept", "dropped"),
    [
        # 選單裡還有選單（維基百科）：外層也要在對的地方結束
        (f"<nav>選單<nav>子選單</nav>項目</nav>{BODY}後面<footer>版權</footer>", "後面", "單項版"),
        (f"<div>登入</div><main>{BODY}<div role=navigation>語言<div>法</div>韓</div>後面</main>",
         "後面", "登語韓"),
        # 文章自己的頁尾是作者、出處
        (f"<div>熱門</div><article>{BODY}<footer>記者</footer></article>", "記者", "熱"),
        (f"{BODY}{BODY}{BODY}<article>{BODY}相關</article>後面", "後面", ""),
        # 好幾篇是列表，每一篇都要
        (f"<article>{BODY}甲</article><article>乙</article>丙", "甲乙丙", ""),
        # 正文太少：多半是判斷錯了
        (f"<nav>目錄</nav><main>載入中</main>{BODY}", "載", "目"),
        (f"<nav>{BODY}</nav>頁面", "頁正", ""),
        # 忘了寫結束標籤
        (f"<nav>選單<main>{BODY}</main>", "正", "選"),
        (f"<nav>選單{BODY}", "選正", ""),
        # 版面用表格排的
        (f"<table><tr><td>登入<tr><td><main>{BODY}</main></table>", "登正", ""),
        (f"<table role=navigation><tr><td>相關</table>{BODY}", "正", "相"),
    ],
)  # fmt: skip
def test_only_main_content_is_kept(html: str, kept: str, dropped: str) -> None:
    text = html_to_text(html)[1]
    assert all(char in text for char in kept)
    assert not any(char in text for char in dropped)


def test_deeply_nested_regions_stay_fast() -> None:
    """每一層都要重看外面的每一層時，這一頁要好幾分鐘。"""
    start = time.perf_counter()
    text = html_to_text("<nav>" * 100_000 + "<p>x</p>" * 100_000 + "</nav>" * 100_000 + BODY)[1]
    assert time.perf_counter() - start < 20
    assert "正文" in text and "x" not in text


def test_huge_spans_do_not_blow_up() -> None:
    cells = "<td rowspan=65534 colspan=1000>x" * 5_000
    text = html_to_text(f"<table><tr>{cells}{'<tr><td>a' * 1_000}</table>")[1]
    assert len(text) < 1_000_000 and text.count("a") == 1_000


def test_layout_tables_keep_paragraphs() -> None:
    html = (
        "<table><tr><td>選單</td><td><h1>標題</h1><p>內文</p>"
        "<table><tr><td>一</td><td>二</td></tr></table></td></tr></table>後面"
    )
    lines = [line for line in html_to_text(html)[1].splitlines() if line]
    assert lines == ["選單", "標題", "內文", "一 | 二", "後面"]


def test_deeply_nested_tables_keep_text() -> None:
    depth = 5_000
    html = "<table><tr><td>" * depth + "內文" + "</td></tr></table>" * depth + "後面"
    assert html_to_text(html)[1].split() == ["內文", "後面"]


def test_superscript_numbers_do_not_join_the_base() -> None:
    html = (
        "<p>3×10<sup>8</sup> m/s、10<sup>−3</sup>、50 m<sup><b>2</b></sup>、"
        "1<sup>st</sup>、H<sub>2</sub>O<sup>[1]</sup></p>"
    )
    assert html_to_text(html)[1] == "3×10⁸ m/s、10⁻³、50 m²、1st、H2O[1]"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<ol><li>甲</li><li><p>乙</p></li></ol>", "1. 甲\n\n2. 乙"),
        ("<ol start=3><li>甲<li value=7>乙<li>丙</ol>", "3. 甲\n7. 乙\n8. 丙"),
        # 巢狀清單各自編號；沒有文字的項目不留下單獨的編號
        (
            "<ol><li>甲<ul><li>子</ul><li><ol><li>乙</ol><li><img><li>丙</ol>",
            "1. 甲\n子\n\n1. 乙\n\n4. 丙",
        ),
        ("<ol reversed><li>甲<li>乙</ol>", "甲\n乙"),
        ("<ruby>漢<rp>(</rp><rt>ㄏㄢˋ</rt><rp>)</rp>字<rt>ㄗˋ</ruby>很難", "漢字很難"),
        ("<ruby>漢<rt>ㄏㄢˋ<p>下一段</p>", "漢\n下一段"),
        ("<select><option>臺北市<option>新北市</select>", "臺北市\n新北市"),
        (
            "<details><summary>可以退貨嗎？</summary>七天內可以</details>",
            "可以退貨嗎？\n七天內可以",
        ),
    ],
)
def test_list_numbers_ruby_and_options(html: str, expected: str) -> None:
    text = html_to_text(html)[1]
    assert text.replace("\n\n", "\n") == expected.replace("\n\n", "\n")


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            '報名請按<a href="https://forms.gle/abc"><b>這裡</b></a>。',
            "報名請按這裡（https://forms.gle/abc）。",
        ),
        (
            '<a href="/files/a b.pdf">115 年度簡章</a>',
            "115 年度簡章（https://a.tw/files/a%20b.pdf）",
        ),
        ('<base href="/x/"><a href="y?z=1">Click here', "Click here（https://a.tw/x/y?z=1）"),
        # 看得出目的地的、頁內的、不是網址的和壞掉的，只留文字
        ('<a href="/about">關於我們</a>', "關於我們"),
        ('<a href="#top">這裡</a><a href="">這裡</a><a>這裡</a>', "這裡這裡這裡"),
        ('<a href="javascript:go()">下載</a><a href="http://[">下載</a>', "下載下載"),
        ('<base href="http://["><a href="/b">連結</a>', "連結（https://a.tw/b）"),
        ('<a href="https://a.tw/b.pdf">https://a.tw/b.pdf</a>', "https://a.tw/b.pdf"),
        (
            "<table><tr><td>週一</td><td></td><td>王醫師<br>"
            '<a href="/r">報名</a></td></tr></table>',
            "週一 | | 王醫師 報名（https://a.tw/r）",
        ),
    ],
)
def test_links_that_do_not_say_where_they_go(html: str, expected: str) -> None:
    assert html_to_text(html, "https://a.tw/news/1")[1] == expected


def test_links_per_page_are_limited() -> None:
    html = '<p><a href="https://a.tw/">下載</a></p>' * 1_000
    assert html_to_text(html)[1].count("https://") == 100


def test_task_lists_show_what_is_done() -> None:
    html = (
        '<ol><li><input type="checkbox" disabled checked> 訂餐廳</li>'
        '<li><input type="checkbox" disabled=""> 買票</li></ul>'
        '<p><input type="checkbox" checked> 記住我<input disabled></p>'
    )
    lines = [line for line in html_to_text(html)[1].splitlines() if line]
    assert lines == ["1. ☑ 訂餐廳", "2. ☐ 買票", "記住我"]


def test_struck_text_is_marked() -> None:
    html = (
        "<p>原價<del>NT$1,000</del><ins>NT$800</ins>、<s> 已\n取消 </s>的活動</p>"
        "<pre><s>a  b</s></pre>"
    )
    assert html_to_text(html)[1] == "原價~~NT$1,000~~NT$800、 ~~已 取消~~ 的活動\n\na  b"


def test_line_breaks_in_short_cells_keep_the_row() -> None:
    html = (
        "<table><tr><th>時段</th><th>週一</th><th>週二</th></tr>"
        "<tr><td>上午</td><td>門診<br>王醫師<br></td><td></td></tr>"
        "<tr><td>下午</td><td><br></td><td>門診<br/>李醫師</td></tr></table>"
    )
    assert html_to_text(html)[1].split("\n") == [
        "時段 | 週一 | 週二",
        "",
        "上午 | 門診 王醫師 |",
        "",
        "下午 | | 門診 李醫師",
    ]


def test_paragraphs_in_short_cells_keep_the_row() -> None:
    html = (
        "<table><tr><td><p>時段</p></td><td><p>週一</p></td><td><p>週二</p></td></tr>"
        "<tr><td><p>下午</p></td><td></td>"
        "<td><div>門診</div><div>李醫師</div><p>205 診</p></td></tr></table>"
    )
    lines = [line for line in html_to_text(html)[1].split("\n") if line]
    assert lines == ["時段 | 週一 | 週二", "下午 | | 門診 李醫師 205 診"]


def test_lists_in_short_cells_keep_the_row() -> None:
    html = (
        "<table><tr><td>下午</td><td></td><td><ul><li>王醫師<li>李醫師</ul></td></tr>"
        "<tr><td>議程</td><td><ol><li>報到</li><li>開場</li></ol></td></tr></table>"
    )
    lines = [line for line in html_to_text(html)[1].split("\n") if line]
    assert lines == ["下午 | | 王醫師 李醫師", "議程 | 1. 報到 2. 開場"]


def test_line_breaks_in_a_single_cell_stay() -> None:
    html = "<table><tr><td><p>第一段</p><p>第二段</p>第三段<br>第四段</td></tr></table>"
    lines = [line for line in html_to_text(html)[1].splitlines() if line]
    assert lines == ["第一段", "第二段", "第三段", "第四段"]


def test_line_breaks_in_long_cells_stay() -> None:
    article = "內文" * 60
    html = f"<table><tr><td>首頁<br>關於</td><td>{article}<br>第二段</td></tr></table>"
    lines = [line for line in html_to_text(html)[1].splitlines() if line]
    assert lines == ["首頁", "關於", article, "第二段"]


_KATEX = (
    '<span class="katex"><span class="katex-mathml"><math><semantics><mrow><msup><mi>x</mi>'
    '<mn>2</mn></msup></mrow><annotation encoding="application/x-tex">x^2</annotation></semantics>'
    '</math></span><span class="katex-html" aria-hidden="true"><span class="base">'
    "<span>x</span><span>2</span></span></span></span>"
)


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<math><mfrac><mn>1</mn><mn>2</mn></mfrac></math>杯", "1/2杯"),
        (
            "<math><mfrac><mrow><mi>a</mi><mo>+</mo><mi>b</mi></mrow><mn>10</mn></mfrac></math>",
            "(a+b)/10",
        ),
        ("<math> <msup> <mi>x</mi> <mn>2</mn> </msup> </math>", "x^2"),
        ("<math><msubsup><mi>x</mi><mi>i</mi><mn>2</mn></msubsup></math>", "x_i^2"),
        ("<math><msqrt><mi>x</mi><mo>+</mo><mn>1</mn></msqrt></math>", "√(x+1)"),
        (
            "<math><mi>f</mi><mo>&#8289;</mo><mi>x</mi><mtext> 或 </mtext><mn>0</mn></math>",
            "fx 或 0",
        ),
        (
            '<math alttext="\\frac {1}{2}"><semantics><mfrac><mn>1</mn><mn>2</mn></mfrac>'
            '<annotation encoding="application/x-tex">\\frac {1}{2}</annotation></semantics>'
            "</math>",
            "\\frac {1}{2}",
        ),
        (f"因為{_KATEX}，所以", "因為x^2，所以"),
        # 只有畫面用的內容時照樣讀
        ('<span class="katex-html"><span>x</span></span>後', "x後"),
        # 沒有寫結束標籤
        ("<p><math><mi>x</mi><p>下一段</p>", "x\n下一段"),
        ("<table><tr><td><math><mi>x</mi><td>乙</table>", "x | 乙"),
        ("<math><mi>x</mi>", "x"),
    ],
)
def test_equations_keep_their_structure(html: str, expected: str) -> None:
    assert html_to_text(html)[1] == expected


def test_deeply_nested_equations_keep_text() -> None:
    depth = 5_000
    html = "<math>" + "<msqrt>" * depth + "<mi>x</mi>" + "</msqrt>" * depth + "</math>後面"
    assert html_to_text(html)[1].endswith("後面")


async def test_pdf_is_read_like_an_attachment(
    session: aiohttp.ClientSession, server: Any, make_pdf: Callable[..., bytes]
) -> None:
    """模型自己找到的 PDF，和使用者貼的連結一樣讀得到（#623）。"""
    base = await server(
        {
            "/ok": _reply(body=make_pdf("First page", "Second page"), content_type=PDF),
            "/broken": _reply(body=b"%PDF-1.7", content_type=PDF),
        }
    )
    result = await _call(session, f"{base}/ok")
    assert not result.is_error and result.content.startswith("<untrusted_content")
    assert "First page" in result.content and "Second page" in result.content
    assert (await _call(session, f"{base}/broken")).is_error


async def test_the_same_page_is_fetched_once_per_turn(
    session: aiohttp.ClientSession, server: Any
) -> None:
    hits = 0

    async def handler(_: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        return web.Response(text=str(hits) * PAGE_CHARS * 2)

    base, pages = await server({"/頁": handler}), PageCache()
    await _call(session, f"{base}/頁", pages=pages)
    second = await _call(session, f"{base}/%E9%A0%81#part", PAGE_CHARS, pages)
    assert hits == 1 and "1" * PAGE_CHARS in second.content
    # 下一個回合（別的 session）重新抓，才讀得到最新的內容
    ctx = dataclasses.replace(CTX, session_id="s2")
    fresh = await make_fetch_url(session, pages).func(FetchUrlArgs(url=f"{base}/頁"), ctx)
    assert hits == 2 and "2" * PAGE_CHARS in fresh.content


async def test_text_from_search_is_only_a_fallback(
    session: aiohttp.ClientSession, server: Any
) -> None:
    """搜尋給的全文可能只有一部分：先自己抓，抓不到或只抓到驗證頁時才用（#623、#626）。"""
    hits = 0

    async def blocked(_: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        return web.Response(status=403)

    base = await server(
        {
            "/open": _reply(text="自己抓到的內容" * 900, content_type="text/plain"),
            "/check": _reply(text="請確認你是真人", content_type="text/plain"),
            "/blocked": blocked,
        }
    )
    pages, found = PageCache(), "搜尋給的全文" * 1500
    for path in ("/open", "/check", "/blocked"):
        pages.put("s1", base + path, Page(base + path, found, "可能不完整。", fetched=False))

    assert "自己抓到的內容" in (await _call(session, f"{base}/open", pages=pages)).content
    assert "搜尋給的全文" in (await _call(session, f"{base}/check", pages=pages)).content
    for offset in (0, PAGE_CHARS):  # 讀下一段時不用再試一次
        result = await _call(session, f"{base}/blocked", offset, pages)
        assert not result.is_error
        assert "搜尋給的全文" in result.content and "（可能不完整。）" in result.content
    assert hits == 1


def test_heading_text_on_its_own_line() -> None:
    """原始碼在標題文字前面換行時，`#` 也要和標題在同一行，才認得出是章節。"""
    html = "<h3><a href='/a'>\n\n  Laura Mackenzie\n </a></h3><p>內文</p>"
    assert html_to_text(html).text == "### Laura Mackenzie\n\n內文"


async def test_find_gives_only_relevant_passages(
    session: aiohttp.ClientSession, server: Any
) -> None:
    filler = "<p>今天天氣很好，大家一起出門散步。</p>" * 1000
    html = f"<h1>王室</h1>{filler}<h2>寵物</h2><p>女王養了柯基犬。</p>{filler}"
    base = await server({"/long": _reply(text=html, content_type="text/html")})
    args = FetchUrlArgs(url=f"{base}/long", find="柯基犬")
    result = await make_fetch_url(session, PageCache()).func(args, CTX)
    assert result.content.startswith("<untrusted_content")
    assert "寵物〕\n## 寵物\n\n女王養了柯基犬。" in result.content
    assert "（全文共" in result.content and len(result.content) < PAGE_CHARS


INDEX = """<title>新聞網</title><nav><a href="/about">關於我們</a></nav>
<main><a href="/news/1"><img src="a.png"></a>
<a href="/news/1"><h3>柯基犬走失</h3><p>三天後找到</p></a>
<a href="/news/1#comments">留言</a><a href="https://other.example/2">颱風接近臺灣</a>
<a href="#top">回到最上面</a><a href="mailto:a@example.com">寫信</a>
<a href="javascript:x()">分享</a>
</main>"""


async def test_lists_links_to_open_next(session: aiohttp.ClientSession, server: Any) -> None:
    hits: list[str] = []

    async def index(request: web.Request) -> web.Response:
        hits.append(request.path)
        return web.Response(text=INDEX + "<p>說明</p>" * 100, content_type="text/html")

    base = await server({"/": index})
    fetch = make_fetch_url(session, PageCache())
    listed = await fetch.func(FetchUrlArgs(url=f"{base}/", links=True), CTX)
    assert listed.content.startswith("<untrusted_content")
    lines = [line for line in listed.content.splitlines() if line.startswith("- ")]
    assert lines == [  # 正文的在前面；同一篇只列一次；頁內、寄信、程式的連結不列
        f"- 柯基犬走失 三天後找到：{base}/news/1",
        "- 颱風接近臺灣：https://other.example/2",
        f"- 關於我們：{base}/about",
    ]
    related = await fetch.func(FetchUrlArgs(url=f"{base}/", links=True, find="台灣颱風"), CTX)
    assert "other.example" in related.content and "/news/1" not in related.content
    unrelated = await fetch.func(FetchUrlArgs(url=f"{base}/", links=True, find="量子"), CTX)
    assert "沒有標題相關的連結" in unrelated.content and "/news/1" in unrelated.content
    assert hits == ["/"]  # 同一頁只抓一次


async def test_index_pages_suggest_listing_links(
    session: aiohttp.ClientSession, server: Any
) -> None:
    titles = "".join(f'<p><a href="/{n}">第 {n} 則新聞的標題</a></p>' for n in range(300))
    prose = "<p>這是一篇很長的文章。</p>" * 100
    base = await server(
        {
            "/index": _reply(text=titles, content_type="text/html"),
            # 選單很長的文章不算
            "/post": _reply(
                text=f"<nav>{titles}</nav><main>{prose}</main>", content_type="text/html"
            ),
            "/none": _reply(text=prose, content_type="text/html"),
        }
    )
    fetch = make_fetch_url(session, PageCache())
    assert "links=true" in (await fetch.func(FetchUrlArgs(url=f"{base}/index"), CTX)).content
    assert "links=true" not in (await fetch.func(FetchUrlArgs(url=f"{base}/post"), CTX)).content
    listed = (await fetch.func(FetchUrlArgs(url=f"{base}/index", links=True), CTX)).content
    assert "共 300 個連結" in listed and "用 find 說明" in listed
    assert len(listed) < PAGE_CHARS + 300
    none = await fetch.func(FetchUrlArgs(url=f"{base}/none", links=True), CTX)
    assert none.is_error and "沒有讀得到的連結" in none.content


def test_old_pages_are_dropped_when_the_cache_is_full() -> None:
    pages = PageCache()
    for name in ("a", "b", "c"):
        pages.put("s", f"https://x.tw/{name}", Page("", name * (MAX_TOTAL_CHARS // 2)))
    assert pages.get("s", "https://x.tw/a") is None
    assert pages.get("s", "https://x.tw/b") and pages.get("s", "https://x.tw/c")
    pages.put("s", "https://x.tw/d", Page("", "d" * (MAX_TOTAL_CHARS + 1)))
    assert pages.get("s", "https://x.tw/d") is None
