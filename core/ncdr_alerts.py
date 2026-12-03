"""NCDR weather alert fetcher — active alerts from Taiwan CWA / NCDR platform."""

import json
import logging
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

FEED_URL = "https://alerts.ncdr.nat.gov.tw/JSONAtomFeeds.ashx"
CAP_NS = {"cap": "urn:oasis:names:tc:emergency:cap:1.2"}

WEATHER_CATEGORIES = {
    "颱風": "🌀",
    "雷雨": "⚡",
    "濃霧": "🌫️",
    "高溫": "🌡️",
    "低溫": "❄️",
    "強風": "💨",
    "降雨": "🌧️",
    "長浪": "🌊",
    "海嘯": "🌊",
    "淹水": "🌊",
    "空氣品質": "😷",
}

COLOR_PRIORITY = {"褐紅": 5, "紫色": 4, "紅色": 3, "橙色": 2, "黃色": 1}

CATEGORY_URLS = {
    "降雨": "https://www.cwa.gov.tw/V8/C/P/Warning/W26.html",
    "強風": "https://www.cwa.gov.tw/V8/C/P/Warning/W25.html",
    "高溫": "https://www.cwa.gov.tw/V8/C/P/Warning/W29.html",
    "低溫": "https://www.cwa.gov.tw/V8/C/P/Warning/W28.html",
    "雷雨": "https://www.cwa.gov.tw/V8/C/P/Warning/W33.html",
    "濃霧": "https://www.cwa.gov.tw/V8/C/P/Warning/W27.html",
    "長浪": "https://www.cwa.gov.tw/V8/C/P/Warning/W37.html",
    "颱風": "https://www.cwa.gov.tw/V8/C/P/Typhoon/TY_WARN.html",
}

FEED_TIMEOUT = 15
CAP_TIMEOUT = 10


def get_weather_alerts(region: str | None = None) -> str:
    """Fetch currently active weather alerts from NCDR.

    Args:
        region: Optional county/city name to filter by (e.g. "臺北市", "高雄市").

    Returns:
        Formatted plain text suitable for AI consumption.
    """
    try:
        resp = httpx.get(FEED_URL, timeout=FEED_TIMEOUT, follow_redirects=True)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.error("Failed to fetch NCDR feed: %s", e)
        return "目前無法取得天氣警報資料，請稍後再試。"

    entries = data.get("entry", [])
    if not entries:
        return "目前無生效天氣警報 ✅"

    weather_entries = []
    for entry in entries:
        author = _get_nested(entry, "author", "name")
        category = _get_nested(entry, "category", "@term")
        if not _is_weather_alert(author, category):
            continue
        weather_entries.append(entry)

    if not weather_entries:
        return "目前無生效天氣警報 ✅"

    alerts = []
    for entry in weather_entries:
        cap_url = _get_nested(entry, "link", "@href")
        category = _get_nested(entry, "category", "@term")
        if not cap_url:
            continue
        try:
            cap_resp = httpx.get(cap_url, timeout=CAP_TIMEOUT, follow_redirects=True)
            cap_resp.raise_for_status()
            parsed = _parse_cap_xml(cap_resp.text, category)
            if parsed:
                parsed["id"] = entry.get("id", "")
                parsed["category"] = category
                updated_str = entry.get("updated", "")
                if updated_str:
                    try:
                        dt = datetime.fromisoformat(updated_str)
                        parsed["updated_ts"] = dt.timestamp()
                    except (ValueError, TypeError):
                        parsed["updated_ts"] = 0
                else:
                    parsed["updated_ts"] = 0
                alerts.append(parsed)
        except Exception as e:
            logger.warning("Failed to fetch/parse CAP %s: %s", cap_url, e)
            continue

    alerts.sort(key=lambda a: a.get("updated_ts", 0), reverse=True)

    if not alerts:
        return "目前無生效天氣警報 ✅"

    return _format_alerts(alerts, region)


def _is_weather_alert(author: str, category: str) -> bool:
    """Check if an entry is a weather-related alert from an allowed source."""
    if category not in WEATHER_CATEGORIES:
        return False
    if category == "空氣品質":
        return author == "環境部"
    if category == "淹水":
        return author in ("中央氣象署", "水利署")
    return author == "中央氣象署"


def _get_nested(obj: dict, *keys: str) -> str:
    """Safely traverse nested dict keys. Returns '' on failure."""
    current = obj
    for key in keys:
        if isinstance(current, dict):
            current = current.get(key, {})
        else:
            return ""
    return str(current) if not isinstance(current, (dict, list)) else ""


def _parse_cap_xml(xml_content: str, category: str) -> dict | None:
    """Parse CAP XML and merge all info blocks."""
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as e:
        logger.warning("XML parse error for %s: %s", category, e)
        return None

    msg_type_elem = root.find("cap:msgType", CAP_NS)
    is_cancel = msg_type_elem is not None and msg_type_elem.text == "Cancel"

    info_elements = root.findall("cap:info", CAP_NS)
    if not info_elements:
        return None

    all_colors = set()
    all_levels = set()
    areas_by_level = {}
    web_url = CATEGORY_URLS.get(category, "https://www.cwa.gov.tw/V8/C/P/Warning/FIFOWS.html")
    effective = "未知"
    expires = "未知"
    headline = f"{category}警報"
    description = "無詳細內容"
    instruction = ""

    for idx, info in enumerate(info_elements):
        if idx == 0:
            headline_elem = info.find("cap:headline", CAP_NS)
            description_elem = info.find("cap:description", CAP_NS)
            instruction_elem = info.find("cap:instruction", CAP_NS)
            web_elem = info.find("cap:web", CAP_NS)
            effective_elem = info.find("cap:effective", CAP_NS)
            expires_elem = info.find("cap:expires", CAP_NS)

            if headline_elem is not None and headline_elem.text:
                headline = headline_elem.text.strip()
            if description_elem is not None and description_elem.text:
                description = description_elem.text.strip()
            if instruction_elem is not None and instruction_elem.text:
                instruction = instruction_elem.text.strip()
            if web_elem is not None and web_elem.text:
                xml_web = web_elem.text.strip()
                if xml_web != "https://www.cwa.gov.tw/V8/C/P/Warning/FIFOWS.html":
                    web_url = xml_web
            if effective_elem is not None and effective_elem.text:
                effective = effective_elem.text.strip()
            if expires_elem is not None and expires_elem.text:
                expires = expires_elem.text.strip()

        alert_color = None
        severity_level = None
        for param in info.findall("cap:parameter", CAP_NS):
            value_name = param.find("cap:valueName", CAP_NS)
            if value_name is not None and value_name.text == "alert_color":
                value = param.find("cap:value", CAP_NS)
                if value is not None and value.text:
                    alert_color = value.text.strip()
                    all_colors.add(alert_color)
            elif value_name is not None and value_name.text == "severity_level":
                value = param.find("cap:value", CAP_NS)
                if value is not None and value.text:
                    severity_level = value.text.strip().replace(" ", "")
                    all_levels.add(severity_level)

        if not alert_color:
            alert_color = "黃色"
            all_colors.add(alert_color)

        if category == "降雨" and severity_level:
            display_key = severity_level
        else:
            display_key = alert_color

        if not is_cancel:
            if display_key not in areas_by_level:
                areas_by_level[display_key] = []
            for area in info.findall("cap:area", CAP_NS):
                area_desc = area.find("cap:areaDesc", CAP_NS)
                if area_desc is not None and area_desc.text:
                    areas_by_level[display_key].append(area_desc.text.strip())
        else:
            if "解除" not in areas_by_level:
                areas_by_level["解除"] = []
            for area in info.findall("cap:area", CAP_NS):
                area_desc = area.find("cap:areaDesc", CAP_NS)
                if area_desc is not None and area_desc.text:
                    areas_by_level["解除"].append(area_desc.text.strip())

    highest_color = max(all_colors, key=lambda c: COLOR_PRIORITY.get(c, 0)) if all_colors else None

    if not is_cancel:
        if category == "降雨" and all_levels:
            level_priority = {"超大豪雨": 4, "大豪雨": 3, "豪雨": 2, "大雨": 1}
            sorted_keys = sorted(all_levels, key=lambda l: level_priority.get(l, 0), reverse=True)
        else:
            sorted_keys = sorted(all_colors, key=lambda c: COLOR_PRIORITY.get(c, 0), reverse=True)
    else:
        sorted_keys = ["解除"]

    return {
        "headline": headline,
        "description": description,
        "instruction": instruction,
        "web_url": web_url,
        "effective": effective,
        "expires": expires,
        "is_cancel": is_cancel,
        "highest_color": highest_color,
        "sorted_keys": sorted_keys,
        "areas_by_level": areas_by_level,
    }


def _format_alerts(alerts: list[dict], region: str | None = None) -> str:
    """Format parsed alerts into human-readable text."""
    tz = ZoneInfo("Asia/Taipei")
    now = datetime.now(tz)
    now_str = now.strftime("%m/%d %H:%M")

    parts = [f"📡 天氣警報（更新時間：{now_str}）"]
    parts.append("")

    region_norm = None
    if region:
        region_norm = region.strip().replace("台", "臺")

    shown = 0
    for alert in alerts:
        if region_norm:
            has_region = False
            for areas in alert["areas_by_level"].values():
                for area in areas:
                    if area.startswith(region_norm):
                        has_region = True
                        break
                if has_region:
                    break
            if not has_region:
                continue

        shown += 1
        category = alert.get("category", "")
        emoji = WEATHER_CATEGORIES.get(category, "📢")
        cancel_label = " — 已解除" if alert.get("is_cancel") else ""
        headline = alert.get("headline", "")
        effective = _fmt_time(alert.get("effective", ""))
        expires = _fmt_time(alert.get("expires", ""))

        parts.append(f"{emoji} {headline}{cancel_label}")
        parts.append(f"生效：{effective} ~ {expires}")

        desc = alert.get("description", "")
        if desc and desc != "無詳細內容":
            if len(desc) > 1500:
                desc = desc[:1497] + "..."
            parts.append(f"說明：{desc}")

        instr = alert.get("instruction", "")
        if instr:
            if len(instr) > 500:
                instr = instr[:497] + "..."
            parts.append(f"注意：{instr}")

        level_emoji = {
            "超大豪雨": "🔴",
            "大豪雨": "🔴",
            "豪雨": "🟠",
            "大雨": "🟡",
            "紅色": "🔴",
            "橙色": "🟠",
            "黃色": "🟡",
            "紫色": "🟣",
            "褐紅": "🟤",
            "解除": "✅",
        }

        for key in alert.get("sorted_keys", []):
            areas = alert["areas_by_level"].get(key, [])
            if not areas:
                continue
            if region_norm:
                filtered = [a for a in areas if a.startswith(region_norm)]
                if not filtered:
                    continue
                areas = filtered

            if len(areas) <= 30:
                areas_text = "、".join(areas)
            else:
                areas_text = "、".join(areas[:30]) + f"...等共 {len(areas)} 個區域"

            if len(areas_text) > 1000:
                areas_text = areas_text[:997] + "..."

            icon = level_emoji.get(key, "📍")
            if category == "降雨":
                parts.append(f"{icon} {key}影響地區：{areas_text}")
            else:
                parts.append(f"{icon} {key}燈號影響地區：{areas_text}")

        web = alert.get("web_url", "")
        if web:
            parts.append(f"📎 {web}")

        parts.append("---")

    if shown == 0 and region:
        return f"目前無影響 {region} 的天氣警報"

    if shown == 0:
        return "目前無生效天氣警報 ✅"

    return "\n".join(parts)


def _fmt_time(time_str: str) -> str:
    """Normalize CAP time string to MM/DD HH:MM format."""
    if not time_str or time_str == "未知":
        return time_str
    try:
        if "T" in time_str:
            dt = datetime.fromisoformat(time_str.replace("+08:00", ""))
            return dt.strftime("%m/%d %H:%M")
    except (ValueError, TypeError):
        pass
    try:
        dt = datetime.strptime(time_str.replace("上午", "AM").replace("下午", "PM"), "%Y/%m/%d %p %I:%M:%S")
        return dt.strftime("%m/%d %H:%M")
    except (ValueError, TypeError):
        pass
    return time_str
