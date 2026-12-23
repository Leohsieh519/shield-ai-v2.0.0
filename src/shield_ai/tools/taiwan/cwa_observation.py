"""`cwa_observation`：中央氣象署的即時觀測（docs/06-skills-extensions-tools.md §2.1，從 v1 移植）。

- 資料集 O-A0001-001（自動氣象站）。

- 一次抓全台約 700 個測站，快取 15 分鐘（沿用 v1）。
- 查詢方式沿用 v1：`station`（測站名稱或站號）優先；否則 `region` 先比對縣市、再比對鄉鎮市區；
  都沒填 = 六都。台 / 臺、常見簡體字、英文縣市（Taichung）、縣市或鄉鎮市區少寫最後一個字
  （「臺中」「淡水」）都可以（`places`）。
- 結果是外部內容，一律包成 `untrusted`（01 §6.3）。錯誤都變成工具結果，讓模型自己決定下一步。
"""

from typing import TYPE_CHECKING, Any

import aiohttp
import structlog
from pydantic import BaseModel, Field

from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.taiwan.cwa import CWA_BASE_URL, CwaClient, CwaError, parse_time
from shield_ai.tools.taiwan.places import (
    MAJOR_CITIES,
    match_counties,
    normalize,
    same_town,
    split_county,
)

PATH = "/api/v1/rest/datastore/O-A0001-001"
CACHE_S = 900
MAX_BYTES = 8 * 1024 * 1024
"""全台測站的資料約 1 MB，比 netguard 預設的 2 MB 上限留多一點空間。"""
FETCH_TIMEOUT_S = 30
MAX_STATIONS = 40
"""一次最多列出幾個測站，避免六都全部列出時塞滿模型的 context。"""

_COMPASS = (
    "北", "北北東", "東北", "東北東", "東", "東南東", "東南", "南南東",
    "南", "南南西", "西南", "西南西", "西", "西北西", "西北", "北北西",
)  # fmt: skip

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

log = structlog.get_logger(__name__)


class CwaObservationArgs(BaseModel):
    region: str | None = Field(
        default=None,
        max_length=20,
        description="Full Chinese name of a county / city (臺北市) or township / district "
        "(秀林鄉, 淡水區), or both (臺北市中山區). Empty = the six special municipalities",
    )
    station: str | None = Field(
        default=None,
        max_length=20,
        description="Station name (淡水, 鞍部) or station ID (C0TB40); overrides region",
    )


def _norm(text: str) -> str:
    return normalize(text)


def _geo(station: dict[str, Any], key: str) -> str:
    return _norm(str(station.get("GeoInfo", {}).get(key, "")))


def match_stations(
    stations: list[dict[str, Any]], region: str | None, station: str | None
) -> list[dict[str, Any]]:
    if station:
        wanted = _norm(station)
        for s in stations:
            if _norm(str(s.get("StationName", ""))) == wanted or s.get("StationId") == wanted:
                return [s]
        return []
    if not region:
        return [s for s in stations if _geo(s, "CountyName") in MAJOR_CITIES]
    # 縣市加鄉鎮市區（「臺北市中山區」：好幾個縣市有同名的區）→ 縣市全名 → 鄉鎮市區全名
    # → 縣市的一部分（「臺中」）→ 鄉鎮市區少了最後一個字（「淡水」）
    # → 縣市和鄉鎮市區都可以省略最後一個字（「台北中山區」「新北板橋」）
    wanted = _norm(region)
    counties = match_counties(region)
    in_counties, town = split_county(region)
    return (
        [s for s in stations if _geo(s, "CountyName") + _geo(s, "TownName") == wanted]
        or [s for s in stations if _geo(s, "CountyName") == wanted]
        or [s for s in stations if _geo(s, "TownName") == wanted]
        or [s for s in stations if _geo(s, "CountyName") in counties]
        or [s for s in stations if same_town(_geo(s, "TownName"), wanted)]
        or [
            s
            for s in stations
            if _geo(s, "CountyName") in in_counties and same_town(_geo(s, "TownName"), town)
        ]
    )


def _number(value: Any) -> float | None:
    """CWA 用 -99（或更小）表示沒有資料。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number <= -99 else number


def _format_station(s: dict[str, Any]) -> str:
    geo = s.get("GeoInfo", {})
    we = s.get("WeatherElement", {})
    temp = _number(we.get("AirTemperature"))
    humidity = _number(we.get("RelativeHumidity"))
    # 日累積雨量，不是現在的雨量（#425）
    rain = _number(we.get("Now", {}).get("Precipitation"))
    speed = _number(we.get("WindSpeed"))
    direction = _number(we.get("WindDirection"))
    weather = str(we.get("Weather") or "")

    wind = "--"
    if speed is not None:
        compass = _COMPASS[round(direction / 22.5) % 16] if direction is not None else ""
        wind = f"{compass}風 {speed:g} m/s" if compass else f"{speed:g} m/s"
    parts = [
        "--" if weather in ("", "-99") else weather,
        "--" if temp is None else f"{temp:g}°C",
        "今日累積雨量 --" if rain is None else f"今日累積雨量 {rain:g} mm",
        "濕度 --" if humidity is None else f"濕度 {humidity:g}%",
        wind,
    ]
    place = f"{geo.get('CountyName', '')}{geo.get('TownName', '')}"
    obs_time = s.get("ObsTime", {}).get("DateTime")
    when = f" {parse_time(obs_time):%m/%d %H:%M}" if obs_time else ""
    return f"{s.get('StationName', '?')}（{place}）{when}：{'，'.join(parts)}"


def format_observation(results: list[dict[str, Any]], label: str) -> str:
    lines = [f"{label} 即時觀測"]
    lines += [_format_station(s) for s in results[:MAX_STATIONS]]
    if len(results) > MAX_STATIONS:
        lines.append(
            f"（還有 {len(results) - MAX_STATIONS} 個測站沒有列出；"
            "要看特定地點請指定鄉鎮市區或測站名稱。）"
        )
    return "\n".join(lines)


async def _observation(client: CwaClient, args: CwaObservationArgs) -> ToolResult:
    try:
        data = await client.get(
            PATH, {"limit": "1000"}, ttl_s=CACHE_S, max_bytes=MAX_BYTES, timeout_s=FETCH_TIMEOUT_S
        )
        stations = [s for s in data["records"]["Station"] if isinstance(s, dict)]
        results = match_stations(stations, args.region, args.station)
        text = format_observation(results, args.station or args.region or "六都")
    except CwaError as exc:
        return ToolResult(str(exc), is_error=True)
    except (KeyError, TypeError, ValueError, AttributeError):
        return ToolResult("中央氣象署回傳的資料格式無法解析，請稍後再試。", is_error=True)
    if not results:
        return ToolResult(
            "找不到符合條件的測站。region 請用縣市全名（如「臺北市」）或鄉鎮市區全名"
            "（如「淡水區」）；station 用測站名稱（如「淡水」）或站號。",
            is_error=True,
        )
    return ToolResult.untrusted(text, source="中央氣象署 O-A0001-001")


def make_cwa_observation(
    web: aiohttp.ClientSession, api_key: str, *, base_url: str = CWA_BASE_URL
) -> ToolSpec:
    """`web` 必須來自 `netguard.create_session()`，由呼叫端建立並負責關閉。"""
    client = CwaClient(web, api_key, base_url=base_url)

    async def run(args: CwaObservationArgs, ctx: ToolContext) -> ToolResult:
        return await _observation(client, args)

    return ToolSpec(
        name="cwa_observation",
        description=(
            "Current observations from Central Weather Administration stations in Taiwan "
            "(temperature, weather, rainfall since midnight, humidity, wind)."
        ),
        when_to_use=(
            "conditions right now. A district name shared by several cities (中山區, 信義區) is "
            "ambiguous: ask which city, then pass both (臺北市中山區)."
        ),
        when_not_to_use="forecasts: use cwa_forecast.",
        args_model=CwaObservationArgs,
        func=run,
        risk=Risk.READ_EXTERNAL,
        flag="tools.cwa_observation",
        timeout_s=40,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec | None:
    if deps.cwa_key is None:
        log.warning("未設定 CWA_API_KEY，不提供 cwa_observation")
        return None
    return make_cwa_observation(deps.web, deps.cwa_key)
