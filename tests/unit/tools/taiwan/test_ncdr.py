"""ncdr_alerts 測試：本機 fake proxy + 照真實格式錄的回應，不打真實 API。

目標網址用公開的 IP 字面值（8.8.8.8），請求一律由本機 fake proxy 回應，不會真的連出去。
fake proxy 在 127.0.0.1：proxy 是可信設定，不經過 netguard 的 IP 檢查。
"""

import asyncio
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from structlog.testing import capture_logs

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.tools.base import Risk, ToolContext, ToolResult
from shield_ai.tools.taiwan import ncdr_alerts
from shield_ai.tools.taiwan.ncdr_alerts import (
    NcdrAlertsArgs,
    NcdrError,
    NcdrFeed,
    fmt_time,
    make_ncdr_alerts,
    normalize_region,
    parse_cap,
)

CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))
TARGET = "http://8.8.8.8"
FEED = f"{TARGET}/feed"
SEEN = web.AppKey("seen", list[tuple[str, str | None]])
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def cap(*infos: str, msg_type: str = "Alert") -> bytes:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">
  <msgType>{msg_type}</msgType>{"".join(infos)}
</alert>""".encode()


def info(color: str, *areas: str, level: str = "", headline: str = "陸上強風特報") -> str:
    params = f"<parameter><valueName>alert_color</valueName><value>{color}</value></parameter>"
    if level:
        params += (
            f"<parameter><valueName>severity_level</valueName><value>{level}</value></parameter>"
        )
    area_xml = "".join(f"<area><areaDesc>{a}</areaDesc></area>" for a in areas)
    return f"""<info><headline>{headline}</headline><description>東北風偏強</description>
  <instruction>行車減速慢行</instruction><web>https://www.cwa.gov.tw/V8/C/P/Warning/W25.html</web>
  <effective>2026-12-10T10:23:00+08:00</effective><expires>2026-12-11T23:00:00+08:00</expires>
  {params}{area_xml}</info>"""


def entry(
    category: str, author: str, href: str = "", summary: str = "", **extra: str
) -> dict[str, Any]:
    return {
        "id": f"{category}-1",
        "title": category,
        "updated": extra.pop("updated", "2026-12-10T10:25:45+08:00"),
        "author": {"name": author},
        "link": {"@rel": "alternate", "@href": href},
        "summary": {"@type": "html", "#text": summary},
        "category": {"@term": category},
        **extra,
    }


@pytest.fixture
async def proxy() -> AsyncIterator[Callable[..., Awaitable[tuple[str, list[Any]]]]]:
    """`await proxy({"/path": body 或 handler})`

    → `(proxy 網址, [(請求網址, Proxy-Authorization)])`。
    """
    servers: list[TestServer] = []

    async def start(routes: dict[str, Any], auth: str = "") -> tuple[str, list[Any]]:
        async def handler(request: web.Request) -> web.StreamResponse:
            request.app[SEEN].append((str(request.url), request.headers.get("Proxy-Authorization")))
            body = routes.get(request.path)
            if body is None:
                return web.Response(status=404)
            if callable(body):
                return await body(request)
            if isinstance(body, bytes):
                return web.Response(body=body, content_type="application/xml")
            return web.json_response(body)

        app = web.Application()
        app[SEEN] = []
        app.router.add_get("/{tail:.*}", handler)
        srv = TestServer(app, host="127.0.0.1")
        await srv.start_server()
        servers.append(srv)
        return f"http://{auth}127.0.0.1:{srv.port}", app[SEEN]

    yield start
    for srv in servers:
        await srv.close()


@pytest.fixture
async def http() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as s:
        yield s


def test_normalize_region() -> None:
    assert normalize_region(" 台北市 ") == "臺北市"
    assert normalize_region("臺東縣") == "臺東縣"
    assert normalize_region("Taitung County") == "臺東縣"


def test_fmt_time() -> None:
    assert fmt_time("2026-12-10T10:23:00+08:00") == "12/10 10:23"
    assert fmt_time("2026/12/11 下午 11:00:00") == "12/11 23:00"
    assert fmt_time("2026/12/10 上午 10:23:00") == "12/10 10:23"
    assert fmt_time("看不懂") == "看不懂"


async def test_feed_via_proxy_with_auth(proxy: Any, http: aiohttp.ClientSession) -> None:
    proxy_url, seen = await proxy({"/feed": {"entry": entry("強風", "中央氣象署")}}, "u:p@")
    feed = NcdrFeed(http, proxy_url, url=FEED)
    assert len(await feed.entries()) == 1  # 只有一筆時 entry 不是陣列
    assert seen == [(FEED, "Basic dTpw")]  # base64("u:p")


async def test_feed_is_cached(proxy: Any, http: aiohttp.ClientSession) -> None:
    # NCDR 3 秒內只能查一次：短時間內重複查詢用快取
    proxy_url, seen = await proxy({"/feed": {"entry": []}})
    now = [0.0]
    feed = NcdrFeed(http, proxy_url, url=FEED, clock=lambda: now[0])
    await feed.entries()
    await feed.entries()
    assert len(seen) == 1
    now[0] = ncdr_alerts.CACHE_S
    await feed.entries()
    assert len(seen) == 2


@pytest.mark.parametrize(
    "body", [{"Warning": "限制存取間隔時間為3秒"}, {"Warning": "請先登入會員。"}, [1, 2]]
)
async def test_feed_rejected(proxy: Any, http: aiohttp.ClientSession, body: Any) -> None:
    proxy_url, _ = await proxy({"/feed": body})
    with pytest.raises(NcdrError):
        await NcdrFeed(http, proxy_url, url=FEED).entries()


async def test_target_still_checked_by_netguard(proxy: Any, http: aiohttp.ClientSession) -> None:
    # proxy 不檢查 IP，但目標主機照樣檢查：內網目標不會送到 proxy
    proxy_url, seen = await proxy({"/feed": {"entry": []}})
    with pytest.raises(NcdrError):
        await NcdrFeed(http, proxy_url, url="http://10.0.0.1/feed").entries()
    assert seen == []


async def test_proxy_credentials_never_leak(http: aiohttp.ClientSession) -> None:
    # 連不上 proxy：錯誤訊息、日誌都不能出現 proxy 網址或帳密
    with socket.socket() as s:  # 拿一個沒人在聽的 port
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proxy_url = f"http://ncdr-user:s3cret-pass@127.0.0.1:{port}"
    spec = make_ncdr_alerts(NcdrFeed(http, proxy_url, url=FEED))
    with capture_logs() as logs:
        result = await spec.func(NcdrAlertsArgs(), CTX)
    assert result.is_error
    assert result.content == "目前連不上 NCDR，無法取得天氣警特報，請稍後再試。"
    assert logs
    for secret in ("s3cret-pass", "ncdr-user", str(port)):
        assert secret not in repr(logs)


def test_parse_cap_rain_levels_sorted() -> None:
    xml = cap(
        info("黃色", "新北市淡水區", level="大雨", headline="大雨特報"),
        info("橙色", "基隆市中正區", "基隆市七堵區", level="豪 雨"),
    )
    alert = parse_cap(xml, "降雨")
    assert alert.headline == "大雨特報"
    assert alert.web_url == "https://www.cwa.gov.tw/V8/C/P/Warning/W25.html"
    assert alert.areas == {"豪雨": ["基隆市中正區", "基隆市七堵區"], "大雨": ["新北市淡水區"]}


WEATHER_ROUTES: dict[str, Any] = {
    "/feed": {
        "entry": [
            entry("強風", "中央氣象署", f"{TARGET}/wind.cap"),
            entry("強風", "中央氣象署", f"{TARGET}/cancel.cap", updated="2026-12-10T19:00+08:00"),
            entry("降雨", "中央氣象署", f"{TARGET}/missing.cap"),  # 讀不到：註明失敗
            entry("颱風", "中央氣象署", "http://8.8.4.4/evil.cap"),  # 別的主機：不讀、註明失敗
            entry("地震", "中央氣象署", f"{TARGET}/quake.cap"),  # 不是天氣類
            entry("強風", "某單位", f"{TARGET}/other.cap"),  # 不是氣象署發布
        ]
    },
    "/wind.cap": cap(info("黃色", "臺中市梧棲區", "桃園市觀音區"), info("橙色", "澎湖縣馬公市")),
    "/cancel.cap": cap(
        info("黃色", "臺北市中正區", headline="陸上強風特報解除"), msg_type="Cancel"
    ),
}


async def _run(
    proxy: Any, http: aiohttp.ClientSession, routes: dict[str, Any], region: str | None = None
) -> tuple[ToolResult, list[Any]]:
    proxy_url, seen = await proxy(routes)
    spec = make_ncdr_alerts(NcdrFeed(http, proxy_url, url=FEED))
    return await spec.func(NcdrAlertsArgs(region=region), CTX), seen


async def test_alerts_all(proxy: Any, http: aiohttp.ClientSession) -> None:
    result, seen = await _run(proxy, http, WEATHER_ROUTES)
    assert not result.is_error
    assert result.content.startswith('<untrusted_content source="NCDR 天氣警特報">')
    assert sorted(url for url, _ in seen) == [
        f"{TARGET}/cancel.cap",
        f"{TARGET}/feed",
        f"{TARGET}/missing.cap",
        f"{TARGET}/wind.cap",
    ]
    text = result.content
    # 新的在前；解除的警報標示「已解除」
    assert text.index("陸上強風特報解除 — 已解除") < text.index("【強風】陸上強風特報\n")
    assert "解除影響地區：臺北市中正區" in text
    assert text.index("橙色燈號影響地區：澎湖縣馬公市") < text.index(
        "黃色燈號影響地區：臺中市梧棲區、桃園市觀音區"
    )
    assert "生效：12/10 10:23 ~ 12/11 23:00" in text
    assert "來源：https://www.cwa.gov.tw/V8/C/P/Warning/W25.html" in text
    # 讀不到的 CAP 不默默略過；註明在不可信區塊外面
    assert text.endswith("</untrusted_content>\n（另有 2 則警報讀取失敗，結果可能不完整。）")


@pytest.mark.parametrize("region", ["台中市", "臺中市", "台中", "Taichung", "Taichung City"])
async def test_alerts_region_tai_variants(
    proxy: Any, http: aiohttp.ClientSession, region: str
) -> None:
    result, _ = await _run(proxy, http, WEATHER_ROUTES, region)
    assert "黃色燈號影響地區：臺中市梧棲區\n" in result.content
    assert "桃園市" not in result.content and "已解除" not in result.content


async def test_alerts_region_no_match(proxy: Any, http: aiohttp.ClientSession) -> None:
    result, _ = await _run(proxy, http, WEATHER_ROUTES, "花蓮縣")
    assert result.content == (
        "目前沒有影響「花蓮縣」的天氣警特報。\n（另有 2 則警報讀取失敗，結果可能不完整。）"
    )


async def test_county_wide_alert_covers_its_districts(
    proxy: Any, http: aiohttp.ClientSession
) -> None:
    routes = {
        "/feed": {"entry": [entry("降雨", "中央氣象署", f"{TARGET}/rain.cap")]},
        "/rain.cap": cap(info("橙色", "臺北市", "新北市淡水區", level="豪雨")),
    }
    result, _ = await _run(proxy, http, routes, "台北市中山區")
    assert "豪雨影響地區：臺北市\n" in result.content

    result, _ = await _run(proxy, http, routes, "新北市板橋區")
    assert result.content == "目前沒有影響「新北市板橋區」的天氣警特報。"


async def test_area_without_county_is_listed_instead_of_reported_as_safe(
    proxy: Any, http: aiohttp.ClientSession
) -> None:
    # 陸上颱風警報的警戒區可以是「恆春半島」：問屏東縣不能回答「沒有影響」
    routes = {
        "/feed": {"entry": [entry("颱風", "中央氣象署", f"{TARGET}/typhoon.cap")]},
        "/typhoon.cap": cap(
            info("紅色", "恆春半島", "臺東縣", "巴士海峽", headline="海上陸上颱風警報")
        ),
    }
    result, _ = await _run(proxy, http, routes, "屏東縣")
    assert "【颱風】海上陸上颱風警報" in result.content
    assert "沒有寫明縣市的警戒區：恆春半島、巴士海峽（請判斷是否包含「屏東縣」）" in result.content
    assert "臺東縣" not in result.content

    result, _ = await _run(proxy, http, routes, "恆春半島")
    assert "紅色燈號影響地區：恆春半島\n" in result.content

    result, _ = await _run(proxy, http, routes)
    assert "紅色燈號影響地區：恆春半島、臺東縣、巴士海峽\n" in result.content
    assert "沒有寫明縣市" not in result.content


async def test_district_without_county_is_not_reported_as_safe(
    proxy: Any, http: aiohttp.ClientSession
) -> None:
    result, _ = await _run(proxy, http, WEATHER_ROUTES, "梧棲區")
    assert result.is_error
    assert "無法確認有沒有警報" in result.content


async def test_alerts_cap_rate_limited(proxy: Any, http: aiohttp.ClientSession) -> None:
    # #151：其中一則 CAP 被 NCDR 擋下、回 JSON 的 Warning：其他照常顯示，並註明讀取失敗
    routes = {
        "/feed": {
            "entry": [
                entry("強風", "中央氣象署", f"{TARGET}/wind.cap"),
                entry("降雨", "中央氣象署", f"{TARGET}/rain.cap"),
            ]
        },
        "/wind.cap": WEATHER_ROUTES["/wind.cap"],
        "/rain.cap": {"Warning": "限制存取間隔時間為3秒"},
    }
    with capture_logs() as logs:
        result, _ = await _run(proxy, http, routes)
    assert not result.is_error
    assert "【強風】陸上強風特報" in result.content
    assert result.content.endswith("\n（另有 1 則警報讀取失敗，結果可能不完整。）")
    assert {"event": "ncdr_cap_failed", "category": "降雨"}.items() <= logs[-1].items()


async def test_alerts_without_failures_has_no_note(proxy: Any, http: aiohttp.ClientSession) -> None:
    routes = {
        "/feed": {"entry": [entry("強風", "中央氣象署", f"{TARGET}/wind.cap")]},
        "/wind.cap": WEATHER_ROUTES["/wind.cap"],
    }
    result, _ = await _run(proxy, http, routes)
    assert result.content.endswith("</untrusted_content>")


async def test_cap_downloads_are_limited(proxy: Any, http: aiohttp.ClientSession) -> None:
    active, peak = 0, 0

    async def slow_cap(_: web.Request) -> web.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return web.Response(body=WEATHER_ROUTES["/wind.cap"], content_type="application/xml")

    n = ncdr_alerts.CAP_CONCURRENCY + 3
    routes: dict[str, Any] = {
        "/feed": {"entry": [entry("強風", "中央氣象署", f"{TARGET}/{i}.cap") for i in range(n)]}
    }
    routes |= {f"/{i}.cap": slow_cap for i in range(n)}
    result, seen = await _run(proxy, http, routes)
    assert len(seen) == n + 1 and not result.is_error
    assert peak == ncdr_alerts.CAP_CONCURRENCY


async def test_alerts_none(proxy: Any, http: aiohttp.ClientSession) -> None:
    result, _ = await _run(proxy, http, {"/feed": {"title": "NCDR_CAP-即時防災資訊(Json)"}})
    assert result.content == "目前沒有生效中的天氣警特報。"


async def test_alerts_all_caps_failed(proxy: Any, http: aiohttp.ClientSession) -> None:
    # feed 說有警報但一則都讀不到：不能回答「沒有警報」
    routes = {"/feed": {"entry": [entry("強風", "中央氣象署", f"{TARGET}/x.cap")]}}
    result, _ = await _run(proxy, http, routes)
    assert result.is_error and "無法取得" in result.content


def test_spec() -> None:
    spec = make_ncdr_alerts(NcdrFeed(None, "http://proxy:8888"))  # type: ignore[arg-type]
    assert spec.name == "ncdr_alerts"
    assert spec.flag == "tools.ncdr_alerts"
    assert spec.risk is Risk.READ_EXTERNAL
    assert spec.parallel_safe
