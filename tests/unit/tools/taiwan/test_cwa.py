"""cwa_forecast / cwa_observation 測試。

本機 fake CWA server，回應照 CWA 的資料格式，不打真實 API。
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from structlog.testing import capture_logs

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.safety import netguard
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.taiwan.cwa_forecast import (
    ALL_REGIONS,
    MAJOR_CITIES,
    CwaForecastArgs,
    make_cwa_forecast,
    match_regions,
)
from shield_ai.tools.taiwan.cwa_observation import (
    MAX_STATIONS,
    CwaObservationArgs,
    format_observation,
    make_cwa_observation,
    match_stations,
)

KEY = "CWA-FAKE-0000-TEST"  # 測試用的假金鑰；gitleaks:allow
CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))
F36 = "/api/v1/rest/datastore/F-C0032-001"
WEEKLY = "/fileapi/v1/opendataapi/F-C0032-005"
OBS = "/api/v1/rest/datastore/O-A0001-001"
SEEN = web.AppKey("seen", list[tuple[str, dict[str, str]]])


def _element(name: str, *values: str) -> dict[str, Any]:
    starts = ["2026-12-10 18:00:00", "2026-12-11 06:00:00", "2026-12-11 18:00:00"]
    ends = ["2026-12-11 06:00:00", "2026-12-11 18:00:00", "2026-12-12 06:00:00"]
    return {
        "elementName": name,
        "time": [
            {"startTime": s, "endTime": e, "parameter": {"parameterName": v}}
            for s, e, v in zip(starts, ends, values, strict=False)
        ],
    }


def _location36(name: str) -> dict[str, Any]:
    return {
        "locationName": name,
        "weatherElement": [
            _element("Wx", "多雲時陰短暫雨", "陰時多雲"),
            _element("PoP", "30", "20"),
            _element("MinT", "16", "17"),
            _element("CI", "稍有寒意至舒適", "舒適"),
            _element("MaxT", "20", "22"),
        ],
    }


FORECAST_36H = {
    "success": "true",
    "result": {"resource_id": "F-C0032-001"},
    "records": {
        "datasetDescription": "三十六小時天氣預報",
        "location": [_location36("臺北市"), _location36("嘉義縣"), _location36("臺中市")],
    },
}
FORECAST_WEEKLY = {
    "cwaopendata": {
        "dataset": {
            "location": [
                {
                    "locationName": "臺北市",
                    "weatherElement": [
                        {
                            "elementName": "Wx",
                            "time": [
                                {
                                    "startTime": "2026-12-11T06:00:00+08:00",
                                    "endTime": "2026-12-11T18:00:00+08:00",
                                    "parameter": {"parameterName": "多雲", "parameterValue": "4"},
                                }
                            ],
                        },
                        {
                            "elementName": "MaxT",
                            "time": [{"parameter": {"parameterName": "21", "parameterUnit": "C"}}],
                        },
                        {
                            "elementName": "MinT",
                            "time": [{"parameter": {"parameterName": "15", "parameterUnit": "C"}}],
                        },
                    ],
                }
            ]
        }
    }
}


def _station(name: str, sid: str, county: str, town: str, **weather: Any) -> dict[str, Any]:
    element = {
        "Weather": "陰",
        "Now": {"Precipitation": 0.0},
        "WindDirection": 45.0,
        "WindSpeed": 2.3,
        "AirTemperature": 18.4,
        "RelativeHumidity": 85,
    }
    element.update(weather)
    return {
        "StationName": name,
        "StationId": sid,
        "ObsTime": {"DateTime": "2026-12-10T14:00:00+08:00"},
        "GeoInfo": {"CountyName": county, "TownName": town, "CountyCode": "65000"},
        "WeatherElement": element,
    }


OBSERVATION = {
    "success": "true",
    "records": {
        "Station": [
            _station("淡水", "466900", "新北市", "淡水區"),
            _station(
                "鞍部", "466910", "臺北市", "北投區",
                Weather="-99", AirTemperature=-99.0, WindSpeed=-99.0, RelativeHumidity=-99,
            ),
            _station("花蓮", "466990", "花蓮縣", "花蓮市", Now={"Precipitation": 2.5}),
            _station("秀林", "C0T9E0", "花蓮縣", "秀林鄉", WindDirection=-99.0),
        ]
    },
}  # fmt: skip


@pytest.fixture(autouse=True)
def trust_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """把 127.0.0.1 當成公開位址，才能對本機 fake server 測試工具本身。"""
    original = netguard._is_public
    monkeypatch.setattr(netguard, "_is_public", lambda a: a == "127.0.0.1" or original(a))


Responder = Callable[[web.Request], Awaitable[web.StreamResponse]]


def json_reply(body: Any, status: int = 200) -> Responder:
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.json_response(body, status=status)

    return handler


DEFAULT_ROUTES = {
    F36: json_reply(FORECAST_36H),
    WEEKLY: json_reply(FORECAST_WEEKLY),
    OBS: json_reply(OBSERVATION),
}


@pytest.fixture
async def cwa() -> AsyncIterator[Callable[..., Awaitable[tuple[str, web.Application]]]]:
    servers: list[TestServer] = []

    async def start(**overrides: Responder) -> tuple[str, web.Application]:
        app = web.Application()
        app[SEEN] = []
        routes = {
            **DEFAULT_ROUTES,
            **{path: overrides[k] for k, path in _NAMES.items() if k in overrides},
        }
        for path, handler in routes.items():

            async def record(request: web.Request, handler: Responder = handler) -> Any:
                request.app[SEEN].append((request.path, dict(request.query)))
                return await handler(request)

            app.router.add_get(path, record)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        servers.append(server)
        return f"http://127.0.0.1:{server.port}", app

    yield start
    for server in servers:
        await server.close()


_NAMES = {"f36": F36, "weekly": WEEKLY, "obs": OBS}


@pytest.fixture
async def web_session() -> AsyncIterator[aiohttp.ClientSession]:
    async with netguard.create_session() as session:
        yield session


async def call(spec: ToolSpec, args: Any) -> ToolResult:
    result: ToolResult = await spec.func(args, CTX)
    return result


# ── cwa_forecast ──


def test_match_regions_follows_v1() -> None:
    assert match_regions(None) == list(MAJOR_CITIES)
    assert match_regions("台中市") == ["臺中市"]
    assert match_regions("台北") == ["臺北市"]
    assert match_regions(" 屏東 ") == ["屏東縣"]
    assert match_regions("嘉義") == ["嘉義市", "嘉義縣"]
    assert match_regions("火星") == []


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Taichung", ["臺中市"]),
        ("New Taipei City", ["新北市"]),
        ("hsinchu county", ["新竹縣"]),
        ("Hsinchu", ["新竹市", "新竹縣"]),
        ("台中市", ["臺中市"]),
        ("新北市板橋區", ["新北市"]),  # 預報只到縣市（#542）
        ("台北中山區", ["臺北市"]),
        ("花蓮市", ["花蓮縣"]),
        ("板橋區", []),
        ("台湾", []),  # 簡體字轉換後仍然不是縣市
    ],
)
def test_match_regions_common_spellings(query: str, expected: list[str]) -> None:
    assert match_regions(query) == expected


async def test_forecast_36h(cwa: Any, web_session: aiohttp.ClientSession) -> None:
    base_url, app = await cwa()
    spec = make_cwa_forecast(web_session, KEY, base_url=base_url)
    result = await call(spec, CwaForecastArgs(region="台北"))

    assert app[SEEN] == [(F36, {"Authorization": KEY})]
    assert not result.is_error
    assert result.content.startswith('<untrusted_content source="中央氣象署 F-C0032-001">')
    assert "臺北市 36 小時預報" in result.content
    assert (
        "12/10（四）18:00–12/11 06:00：多雲時陰短暫雨，16–20°C，稍有寒意至舒適，降雨機率 30%"
        in result.content
    )
    assert "12/11（五）06:00–18:00：陰時多雲，17–22°C，舒適，降雨機率 20%" in result.content
    assert "嘉義縣" not in result.content and "臺中市" not in result.content
    assert KEY not in result.content


async def test_forecast_defaults_to_major_cities(
    cwa: Any, web_session: aiohttp.ClientSession
) -> None:
    base_url, _ = await cwa()
    spec = make_cwa_forecast(web_session, KEY, base_url=base_url)
    result = await call(spec, CwaForecastArgs())
    assert "臺北市" in result.content and "臺中市" in result.content
    assert "嘉義縣" not in result.content


async def test_forecast_weekly(cwa: Any, web_session: aiohttp.ClientSession) -> None:
    base_url, app = await cwa()
    spec = make_cwa_forecast(web_session, KEY, base_url=base_url)
    result = await call(spec, CwaForecastArgs(region="臺北市", period="weekly"))

    assert app[SEEN] == [(WEEKLY, {"downloadType": "WEB", "format": "JSON", "Authorization": KEY})]
    assert "臺北市 一週預報\n12/11（五）06:00–18:00：多雲，15–21°C" in result.content
    assert "降雨機率" not in result.content


async def test_forecast_unknown_region_does_not_call_api(
    cwa: Any, web_session: aiohttp.ClientSession
) -> None:
    base_url, app = await cwa()
    spec = make_cwa_forecast(web_session, KEY, base_url=base_url)
    result = await call(spec, CwaForecastArgs(region="火星"))
    assert result.is_error
    assert "找不到「火星」" in result.content and "、".join(ALL_REGIONS) in result.content
    assert app[SEEN] == []


async def test_forecast_is_cached(cwa: Any, web_session: aiohttp.ClientSession) -> None:
    base_url, app = await cwa()
    spec = make_cwa_forecast(web_session, KEY, base_url=base_url)
    await call(spec, CwaForecastArgs(region="臺北市"))
    await call(spec, CwaForecastArgs(region="臺中市"))
    await call(spec, CwaForecastArgs(region="臺中市", period="weekly"))
    assert [path for path, _ in app[SEEN]] == [F36, WEEKLY]


async def _text(request: web.Request) -> web.Response:
    return web.Response(text="<html>維護中</html>")


@pytest.mark.parametrize(
    ("responder", "expected"),
    [
        (json_reply({"message": "Unauthorized"}, status=401), "設定錯誤"),
        (json_reply({}, status=500), "HTTP 500"),
        (_text, "無法解析"),
        (json_reply({"success": "true"}), "格式無法解析"),
    ],
)
async def test_errors_become_tool_errors_without_key(
    cwa: Any, web_session: aiohttp.ClientSession, responder: Responder, expected: str
) -> None:
    base_url, _ = await cwa(f36=responder, obs=responder)
    with capture_logs() as logs:
        for spec, args in [
            (make_cwa_forecast(web_session, KEY, base_url=base_url), CwaForecastArgs()),
            (make_cwa_observation(web_session, KEY, base_url=base_url), CwaObservationArgs()),
        ]:
            result = await call(spec, args)
            assert result.is_error and expected in result.content
            assert KEY not in result.content
    assert KEY not in repr(logs)


async def test_connection_failure(web_session: aiohttp.ClientSession) -> None:
    spec = make_cwa_forecast(web_session, KEY, base_url="http://127.0.0.1:1")
    with capture_logs() as logs:
        result = await call(spec, CwaForecastArgs())
    assert result.is_error and "連線失敗" in result.content
    assert KEY not in result.content and KEY not in repr(logs)


# ── cwa_observation ──


async def test_observation_default_major_cities(
    cwa: Any, web_session: aiohttp.ClientSession
) -> None:
    base_url, app = await cwa()
    spec = make_cwa_observation(web_session, KEY, base_url=base_url)
    result = await call(spec, CwaObservationArgs())

    assert app[SEEN] == [(OBS, {"limit": "1000", "Authorization": KEY})]
    assert result.content.startswith('<untrusted_content source="中央氣象署 O-A0001-001">')
    assert "六都 即時觀測" in result.content
    assert (
        "淡水（新北市淡水區） 12/10 14:00：陰，18.4°C，今日累積雨量 0 mm，濕度 85%，東北風 2.3 m/s"
        in result.content
    )
    # -99 = 沒有資料
    assert (
        "鞍部（臺北市北投區） 12/10 14:00：--，--，今日累積雨量 0 mm，濕度 --，--" in result.content
    )
    assert "花蓮" not in result.content
    assert KEY not in result.content


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"station": "淡水"}, ["淡水"]),
        ({"station": "C0T9E0"}, ["秀林"]),
        ({"station": "淡水", "region": "花蓮縣"}, ["淡水"]),  # station 優先
        ({"region": "台北市"}, ["鞍部"]),
        ({"region": "花蓮县"}, ["花蓮", "秀林"]),  # 簡體字（v1 的對照表）
        ({"region": "秀林鄉"}, ["秀林"]),  # 鄉鎮市區
        # #233：常見寫法
        ({"region": "Hualien County"}, ["花蓮", "秀林"]),
        ({"region": "taipei"}, ["鞍部"]),
        ({"region": "台北"}, ["鞍部"]),  # 縣市少了「市」
        ({"region": "淡水"}, ["淡水"]),  # 鄉鎮市區少了「區」
        ({"region": "秀林"}, ["秀林"]),
        ({"region": "台北市北投區"}, ["鞍部"]),  # 縣市加行政區
    ],
)
async def test_observation_matching_follows_v1(
    cwa: Any, web_session: aiohttp.ClientSession, args: dict[str, str], expected: list[str]
) -> None:
    base_url, _ = await cwa()
    spec = make_cwa_observation(web_session, KEY, base_url=base_url)
    result = await call(spec, CwaObservationArgs(**args))
    names = [line.split("（")[0] for line in result.content.splitlines()[2:-1]]
    assert names == expected


async def test_observation_details_and_not_found(
    cwa: Any, web_session: aiohttp.ClientSession
) -> None:
    base_url, app = await cwa()
    spec = make_cwa_observation(web_session, KEY, base_url=base_url)
    result = await call(spec, CwaObservationArgs(region="花蓮縣"))
    assert "今日累積雨量 2.5 mm" in result.content
    assert "秀林（花蓮縣秀林鄉） 12/10 14:00：陰，18.4°C，今日累積雨量 0 mm，濕度 85%，2.3 m/s" in (
        result.content
    )

    result = await call(spec, CwaObservationArgs(region="中山"))
    assert result.is_error and "找不到符合條件的測站" in result.content
    assert len(app[SEEN]) == 1  # 第二次用快取


def test_observation_caps_station_count() -> None:
    station = OBSERVATION["records"]["Station"][0]  # type: ignore[index]
    text = format_observation([station] * (MAX_STATIONS + 5), "六都")
    assert text.count("淡水（") == MAX_STATIONS
    assert "還有 5 個測站沒有列出" in text


def test_spec_metadata() -> None:
    for spec, name, timeout in [
        (make_cwa_forecast(None, KEY), "cwa_forecast", 20),  # type: ignore[arg-type]
        (make_cwa_observation(None, KEY), "cwa_observation", 40),  # type: ignore[arg-type]
    ]:
        assert (spec.name, spec.risk, spec.flag, spec.parallel_safe, spec.timeout_s) == (
            name,
            Risk.READ_EXTERNAL,
            f"tools.{name}",
            True,
            timeout,
        )


@pytest.mark.parametrize("region", ["新北淡水", "新北淡水區", "新北市淡水", "台北北投區"])
def test_match_stations_county_with_town_in_short(region: str) -> None:
    stations = OBSERVATION["records"]["Station"]  # type: ignore[index]
    found = match_stations(stations, region, None)
    assert [s["StationName"] for s in found] == ["鞍部" if "北投" in region else "淡水"]


def test_match_stations_town_must_be_in_the_county() -> None:
    stations = OBSERVATION["records"]["Station"]  # type: ignore[index]
    assert match_stations(stations, "台北淡水區", None) == []
