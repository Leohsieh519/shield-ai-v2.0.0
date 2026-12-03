"""NCDR work/school suspension fetcher — from DGPA via NCDR CAP platform."""

import json
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger(__name__)

FEED_URL = "https://alerts.ncdr.nat.gov.tw/JSONAtomFeed.ashx?AlertType=33"
FEED_TIMEOUT = 15

TZ = ZoneInfo("Asia/Taipei")


def get_work_suspensions(region: str | None = None) -> str:
    """Fetch work/school suspension info from NCDR.

    Args:
        region: Optional county/city name to filter (e.g. "高雄市", "屏東縣").

    Returns:
        Formatted text suitable for AI consumption.
    """
    try:
        resp = httpx.get(FEED_URL, timeout=FEED_TIMEOUT, follow_redirects=True)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.error("Failed to fetch NCDR suspension feed: %s", e)
        return "目前無法取得停班停課資料，請稍後再試。"

    entries = data.get("entry", [])
    if not entries:
        return "目前無停班停課資訊 ✅"

    susp_entries = []
    for entry in entries:
        category = _nested(entry, "category", "@term")
        if category != "停班停課":
            continue
        summary = _nested(entry, "summary", "#text")
        if summary.startswith("[停班停課通知]"):
            summary = summary[8:]
        area = summary.split(":")[0] if ":" in summary else ""
        effective = entry.get("effective", "未知")
        expires = entry.get("expires", "未知")
        susp_entries.append({
            "summary": summary,
            "area": area,
            "effective": effective,
            "expires": expires,
            "updated": entry.get("updated", ""),
        })

    if not susp_entries:
        return "目前無停班停課資訊 ✅"

    region_norm = region.strip() if region else None

    if region_norm:
        filtered = [e for e in susp_entries if region_norm in e.get("area", "") or region_norm in e.get("summary", "")]
        if not filtered:
            return f"目前無 {region_norm} 的停班停課資訊"
        susp_entries = filtered

    susp_entries.sort(key=lambda e: e.get("updated", ""), reverse=True)

    now = datetime.now(TZ)
    now_str = now.strftime("%m/%d %H:%M")

    parts = [f"📋 停班停課資訊（更新時間：{now_str}）"]
    parts.append("")

    shown = 0
    for se in susp_entries:
        shown += 1
        effective_fmt = _fmt_time(se["effective"])
        expires_fmt = _fmt_time(se["expires"])
        parts.append(f"{shown}. {se['summary']}")
        parts.append(f"   生效：{effective_fmt} ~ {expires_fmt}")
        parts.append("---")

    if shown == 0:
        return "目前無停班停課資訊 ✅"

    return "\n".join(parts)


def _nested(obj: dict, *keys: str) -> str:
    """Safely traverse nested dict keys. Returns '' on failure."""
    current = obj
    for key in keys:
        if isinstance(current, dict):
            current = current.get(key, {})
        else:
            return ""
    return str(current) if not isinstance(current, (dict, list)) else ""


def _fmt_time(time_str: str) -> str:
    """Normalize time string to MM/DD HH:MM."""
    if not time_str or time_str == "未知":
        return time_str
    try:
        if "T" in time_str:
            dt = datetime.fromisoformat(time_str.replace("+08:00", ""))
            return dt.strftime("%m/%d %H:%M")
    except (ValueError, TypeError):
        pass
    try:
        dt = datetime.strptime(
            time_str.replace("上午", "AM").replace("下午", "PM"),
            "%Y/%m/%d %p %I:%M:%S",
        )
        return dt.strftime("%m/%d %H:%M")
    except (ValueError, TypeError):
        pass
    return time_str
