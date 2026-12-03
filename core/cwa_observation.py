"""CWA real-time weather observation client (O-A0001-001)."""

import json
import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

ENDPOINT = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/O-A0001-001"
CACHE_TTL = 900  # 15 minutes

MAJOR_CITIES = ["臺北市", "新北市", "桃園市", "臺中市", "臺南市", "高雄市"]

_cache: dict[str, tuple[float, str]] = {}


async def _fetch_all(api_key: str) -> list[dict]:
    now = time.time()
    key = "observation_all"
    if key in _cache and _cache[key][0] > now:
        logger.info("CWA observation cache HIT")
        return json.loads(_cache[key][1])

    logger.info("CWA observation cache MISS — fetching ~700 stations")
    params = {"Authorization": api_key, "limit": 1000}
    async with httpx.AsyncClient(timeout=60.0, verify=False) as client:
        resp = await client.get(ENDPOINT, params=params)
        resp.raise_for_status()
        raw = resp.text
    _cache[key] = (now + CACHE_TTL, raw)
    data = json.loads(raw)
    return data.get("records", {}).get("Station", [])


_SIMPLIFIED_MAP = str.maketrans({
    "台": "臺", "园": "園", "县": "縣", "龙": "龍", "湾": "灣",
    "当": "當", "发": "發", "务": "務", "报": "報", "门": "門",
    "关": "關", "体": "體", "点": "點", "时": "時", "气": "氣",
    "温": "溫", "湿": "濕", "风": "風", "云": "雲",
})

def _norm(s: str) -> str:
    return s.strip().translate(_SIMPLIFIED_MAP)


def _match_stations(stations: list, region: str | None, station: str | None) -> list[dict]:
    stations = [s for s in stations if isinstance(s, dict)]
    if station:
        sn = _norm(station)
        for s in stations:
            if _norm(s.get("StationName", "")) == sn or s.get("StationId", "") == sn:
                return [s]
        return []

    if not region:
        return [s for s in stations if s.get("GeoInfo", {}).get("CountyName", "") in MAJOR_CITIES]

    rn = _norm(region)

    # Match by county
    matched = [s for s in stations if _norm(s.get("GeoInfo", {}).get("CountyName", "")) == rn]
    if matched:
        return matched

    # Match by town
    matched = [s for s in stations if _norm(s.get("GeoInfo", {}).get("TownName", "")) == rn]
    if matched:
        return matched

    return []


def _v(val: str, unit: str = "") -> str:
    if val in ("-99", "-99.0", ""):
        return "--"
    return f"{val}{unit}"


def _format_station(s) -> str:
    if not isinstance(s, dict):
        return f"⚠ 無法解析的測站資料：{s!r}"
    name = s.get("StationName", "?")
    geo = s.get("GeoInfo", {})
    we = s.get("WeatherElement", {})
    town = geo.get("TownName", "")
    temp = _v(we.get("AirTemperature", ""), "°C")
    weather = we.get("Weather", "")
    precip = we.get("Now", {}).get("Precipitation", "0.0")
    precip_s = _v(precip, "mm") if precip not in ("0.0", "0") else "降雨0mm"
    humid = _v(we.get("RelativeHumidity", ""), "%")
    wspd = we.get("WindSpeed", "")
    wdir = we.get("WindDirection", "")

    wind_s = "風--"
    if wspd not in ("-99", "-99.0", ""):
        comp = ""
        if wdir not in ("-99", "-99.0", ""):
            try:
                d = float(wdir)
                dirs = ["北", "北北東", "東北", "東北東", "東", "東南東", "東南", "南南東",
                        "南", "南南西", "西南", "西南西", "西", "西北西", "西北", "北北西"]
                idx = round(d / 22.5) % 16
                comp = dirs[idx]
            except ValueError:
                pass
        wind_s = f"{comp}{wspd}m/s" if comp else f"{wspd}m/s"

    return f"🌡 {name:6s} {temp:6s} {weather:4s} {precip_s:9s} 濕度{humid:3s} {wind_s:12s} [{town}]"


def _format_output(results: list[dict], region: str | None, station: str | None) -> str:
    if not results:
        return "找不到符合條件的測站資料。"

    tz = ZoneInfo("Asia/Taipei")
    now_str = datetime.now(tz).strftime("%m/%d %H:%M")

    if station:
        title = f"📡 {station} 即時觀測 ({now_str})"
    elif region:
        title = f"📡 {region} 即時觀測 ({now_str})"
    else:
        title = f"📡 六都即時觀測 ({now_str})"

    lines = [title, "━" * 30]
    for s in results:
        lines.append(_format_station(s))
    return "\n".join(lines)


async def get_weather_observation(
    api_key: str,
    region: str | None = None,
    station: str | None = None,
) -> str:
    stations = await _fetch_all(api_key)
    results = _match_stations(stations, region, station)
    return _format_output(results, region, station)
