"""CWA (Central Weather Administration) weather forecast client."""

import json
import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

ALL_REGIONS = [
    "臺北市", "新北市", "桃園市", "臺中市", "臺南市", "高雄市",
    "基隆市", "新竹市", "新竹縣", "苗栗縣", "彰化縣", "南投縣",
    "雲林縣", "嘉義市", "嘉義縣", "屏東縣", "宜蘭縣", "花蓮縣",
    "臺東縣", "澎湖縣", "金門縣", "連江縣",
]

MAJOR_CITIES = ["臺北市", "新北市", "桃園市", "臺中市", "臺南市", "高雄市"]

ENDPOINTS = {
    "36h": "https://opendata.cwa.gov.tw/api/v1/rest/datastore/F-C0032-001",
    "weekly": "https://opendata.cwa.gov.tw/fileapi/v1/opendataapi/F-C0032-005",
}

CACHE_TTL = {
    "36h": 1800,
    "weekly": 7200,
}

_cache: dict[str, tuple[float, str]] = {}


async def _cached_or_fetch(key: str, ttl: int, url: str, params: dict) -> str:
    now = time.time()
    if key in _cache and _cache[key][0] > now:
        logger.info("CWA cache HIT: %s", key)
        return _cache[key][1]
    logger.info("CWA cache MISS: %s", key)
    async with httpx.AsyncClient(timeout=15.0, verify=False) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        data = resp.text
    _cache[key] = (now + ttl, data)
    return data


def _match_regions(query: str | None) -> list[str]:
    if not query:
        return list(MAJOR_CITIES)
    norm = query.strip().replace("台", "臺")
    if norm in ALL_REGIONS:
        return [norm]
    matches = [r for r in ALL_REGIONS if norm in r]
    return matches


def _format_36h(data: dict, regions: list[str]) -> str:
    tz = ZoneInfo("Asia/Taipei")
    locations = data.get("records", {}).get("location", [])
    output = []
    for loc in locations:
        name = loc["locationName"]
        if name not in regions:
            continue
        elements = {e["elementName"]: e["time"] for e in loc["weatherElement"]}
        wx_times = elements.get("Wx", [])
        pop_times = elements.get("PoP", [])
        mint_times = elements.get("MinT", [])
        maxt_times = elements.get("MaxT", [])
        ci_times = elements.get("CI", [])
        output.append(f"📋 {name} 36小時預報")
        output.append("━━━━━━━━━━━━━━━━━")
        for i, slot in enumerate(wx_times):
            st = datetime.fromisoformat(slot["startTime"]).astimezone(tz)
            wx = slot["parameter"]["parameterName"]
            pop = pop_times[i]["parameter"]["parameterName"] if i < len(pop_times) else "?"
            ci = ci_times[i]["parameter"]["parameterName"] if i < len(ci_times) else "?"
            maxt = maxt_times[i]["parameter"]["parameterName"] if i < len(maxt_times) else "?"
            mint = mint_times[i]["parameter"]["parameterName"] if i < len(mint_times) else "?"
            label = st.strftime("%m/%d " + ("白天" if st.hour < 18 else "晚上"))
            output.append(f"{label}：{wx} {mint}~{maxt}°C {ci} 降雨{pop}%")
        output.append("")
    text = "\n".join(output).strip()
    return text if text else "目前無預報資料。"


def _format_weekly(data: dict, regions: list[str]) -> str:
    tz = ZoneInfo("Asia/Taipei")
    locations = data.get("cwaopendata", {}).get("dataset", {}).get("location", [])
    output = []
    for loc in locations:
        name = loc["locationName"]
        if name not in regions:
            continue
        elements = {e["elementName"]: e["time"] for e in loc["weatherElement"]}
        wx_times = elements.get("Wx", [])
        maxt_times = elements.get("MaxT", [])
        mint_times = elements.get("MinT", [])
        output.append(f"📋 {name} 一週預報")
        output.append("━━━━━━━━━━━━━━━━━")
        for i, slot in enumerate(wx_times):
            st = datetime.fromisoformat(slot["startTime"]).astimezone(tz)
            wx = slot["parameter"]["parameterName"]
            maxt = maxt_times[i]["parameter"]["parameterName"] if i < len(maxt_times) else "?"
            mint = mint_times[i]["parameter"]["parameterName"] if i < len(mint_times) else "?"
            label = st.strftime("%m/%d(%a) " + ("白天" if st.hour < 18 else "晚上"))
            output.append(f"{label}：{wx} {mint}~{maxt}°C")
        output.append("")
    text = "\n".join(output).strip()
    return text if text else "目前無預報資料。"


async def get_weather_forecast(
    api_key: str,
    region: str | None = None,
    period: str = "36h",
) -> str:
    regions = _match_regions(region)
    if not regions:
        return f"找不到「{region}」的資料。可用縣市：{'、'.join(ALL_REGIONS)}"

    if period not in ENDPOINTS:
        return f"不支援的預報期間：{period}，請用 36h 或 weekly。"

    cache_key = f"forecast_{period}"
    params = {"Authorization": api_key}
    if period == "weekly":
        params["downloadType"] = "WEB"
        params["format"] = "JSON"

    raw = await _cached_or_fetch(cache_key, CACHE_TTL[period], ENDPOINTS[period], params)
    data = json.loads(raw)

    if period == "36h":
        return _format_36h(data, regions)
    else:
        return _format_weekly(data, regions)
