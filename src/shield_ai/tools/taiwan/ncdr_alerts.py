"""`ncdr_alerts`：目前生效的天氣警特報（從 v1 `core/ncdr_alerts.py` 移植，改為全 async）。

- 從 NCDR 總 feed 挑出氣象署（空品：環境部；淹水：氣象署、水利署）發布的天氣類警報，
  再讀每則警報的 CAP XML 取得標題、說明、燈號與影響地區。
- 連 NCDR 一律經過主機管理員設定的 HTTP proxy（`NCDR_PROXY_URL`）。netguard 的套用方式：
  目標網址照樣檢查（只允許 http / https、目標主機解析出來必須是公開 IP），proxy 是可信設定、
  不做 IP 檢查（見 `netguard.fetch`）。CAP 網址來自 feed（外部資料），只允許和 feed 同一個主機。
- proxy 網址可能含帳號密碼：不寫進日誌、錯誤訊息或工具結果（日誌只記錯誤類型）。
- NCDR 限制 3 秒內只能查一次（超過時回 `{"Warning": "限制存取間隔時間為3秒"}`），
  所以 feed 快取一小段時間。v1 讀完 feed 後馬上逐一讀 CAP，可見這個限制應該只套用在 feed
  （`.ashx`），不是每個 CAP 檔；但沒有實測，所以 CAP 仍限制同時下載數，讀不到的在結果裡註明。
- 結果是外部內容，一律包成 `untrusted`（01 §6.3）。
"""

import asyncio
import json
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

import aiohttp
import structlog
from pydantic import BaseModel, Field
from yarl import URL

from shield_ai.safety import netguard
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.taiwan.places import ALL_REGIONS, normalize

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

log = structlog.get_logger(__name__)

FEED_URL = "https://alerts.ncdr.nat.gov.tw/JSONAtomFeeds.ashx"
CACHE_S = 60.0
TAIWAN = timezone(timedelta(hours=8), "Asia/Taipei")
"""台灣沒有夏令時間，用固定位移，不需要 `zoneinfo`（同 `current_time`）。"""

CAP_TIMEOUT_S = 10
CAP_CONCURRENCY = 3
"""同時下載的 CAP 數量上限（同一個 `NcdrFeed` 的所有查詢共用）。"""
_CAP = "{urn:oasis:names:tc:emergency:cap:1.2}"
_DEFAULT_WEB = "https://www.cwa.gov.tw/V8/C/P/Warning/FIFOWS.html"
WEATHER_CATEGORIES = {
    "颱風", "雷雨", "濃霧", "高溫", "低溫", "強風", "降雨", "長浪", "海嘯", "淹水", "空氣品質",
}  # fmt: skip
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
LEVEL_ORDER = ["超大豪雨", "大豪雨", "豪雨", "大雨", "褐紅", "紫色", "紅色", "橙色", "黃色"]
"""由重到輕。降雨用雨量等級分組，其他用燈號顏色。"""
MAX_AREAS = 30


class NcdrError(Exception):
    """連不上 NCDR 或回應不能用。不帶任何網址（proxy 網址可能含帳密）。"""


class NcdrFeed:
    """經 proxy 讀 NCDR。`http` 用一般 session（不是 `netguard.create_session()`，
    那個的 resolver 會擋掉在內網的 proxy）；`url`、`clock` 只給測試替換。
    """

    def __init__(
        self,
        http: aiohttp.ClientSession,
        proxy: str,
        *,
        url: str = FEED_URL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http
        self._proxy = proxy
        self._url = url
        self._host = URL(url).host
        self._clock = clock
        self._lock = asyncio.Lock()
        self._cached: tuple[float, list[dict[str, Any]]] | None = None
        self.cap_slots = asyncio.Semaphore(CAP_CONCURRENCY)

    async def get(self, url: str, timeout_s: float = netguard.TIMEOUT_S) -> bytes:
        if URL(url).host != self._host:
            raise NcdrError
        try:
            result = await netguard.fetch(self._http, url, timeout_s=timeout_s, proxy=self._proxy)
        except (netguard.NetguardError, aiohttp.ClientError, ValueError) as exc:
            log.warning("ncdr_fetch_failed", error=type(exc).__name__)
            raise NcdrError from None
        if result.status >= 400:
            log.warning("ncdr_fetch_failed", status=result.status)
            raise NcdrError
        return result.body

    async def entries(self) -> list[dict[str, Any]]:
        async with self._lock:
            now = self._clock()
            if self._cached is not None and now - self._cached[0] < CACHE_S:
                return self._cached[1]
            try:
                data = json.loads(await self.get(self._url))
            except ValueError:
                raise NcdrError from None
            if not isinstance(data, dict) or "Warning" in data:
                log.warning("ncdr_feed_rejected")
                raise NcdrError
            entries = data.get("entry", [])
            if isinstance(entries, dict):  # XML 轉 JSON：只有一筆時不是陣列
                entries = [entries]
            self._cached = (now, [e for e in entries if isinstance(e, dict)])
            return self._cached[1]


def nested(obj: Any, *keys: str) -> str:
    """依序取巢狀欄位，取不到或不是純量時回傳空字串。"""
    for key in keys:
        obj = obj.get(key) if isinstance(obj, dict) else None
    return "" if obj is None or isinstance(obj, dict | list) else str(obj)


def normalize_region(name: str) -> str:
    """縣市名稱一律用「臺」比對（v1 的行為）：「台北市」和「臺北市」視為相同；英文縣市也可以。"""
    return normalize(name)


def _affects(area: str, target: str) -> bool:
    """整個縣市的警報（臺北市）也影響底下的行政區（臺北市中山區）。"""
    area = normalize_region(area)
    return area.startswith(target) or target.startswith(area)


def _in_a_county(name: str) -> bool:
    target = normalize_region(name)
    return target.startswith(ALL_REGIONS) or any(c.startswith(target) for c in ALL_REGIONS)


def fmt_time(text: str) -> str:
    """ISO 8601 或「2026/12/10 下午 05:00:00」→「12/10 17:00」；看不懂就原樣回傳。"""
    try:
        if "T" in text:
            return datetime.fromisoformat(text).strftime("%m/%d %H:%M")
        dt = datetime.strptime(
            text.replace("上午", "AM").replace("下午", "PM"), "%Y/%m/%d %p %I:%M:%S"
        )
        return dt.strftime("%m/%d %H:%M")
    except ValueError:
        return text


class NcdrAlertsArgs(BaseModel):
    region: str | None = Field(
        default=None,
        max_length=20,
        description="Only this county / city, in Chinese, e.g. 臺北市, 高雄市. "
        "Empty = all of Taiwan",
    )


@dataclass
class Alert:
    category: str
    updated: str
    headline: str
    description: str = ""
    instruction: str = ""
    web_url: str = ""
    effective: str = ""
    expires: str = ""
    is_cancel: bool = False
    areas: dict[str, list[str]] = field(default_factory=dict)
    """等級（燈號或雨量等級；解除時是「解除」）→ 影響地區，由重到輕。"""


def is_weather_alert(author: str, category: str) -> bool:
    if category not in WEATHER_CATEGORIES:
        return False
    if category == "空氣品質":
        return author == "環境部"
    if category == "淹水":
        return author in ("中央氣象署", "水利署")
    return author == "中央氣象署"


def _text(elem: ET.Element, tag: str) -> str:
    found = elem.find(_CAP + tag)
    return (found.text or "").strip() if found is not None else ""


def parse_cap(xml: bytes, category: str, updated: str = "") -> Alert:
    """CAP XML → `Alert`。多個 `<info>` 的地區依等級合併；標題等欄位取第一個。"""
    root = ET.fromstring(xml)
    infos = root.findall(_CAP + "info")
    if not infos:
        raise ValueError("CAP 沒有 info")
    first = infos[0]
    web = _text(first, "web")
    alert = Alert(
        category=category,
        updated=updated,
        headline=_text(first, "headline") or f"{category}警報",
        description=_text(first, "description"),
        instruction=_text(first, "instruction"),
        web_url=web if web and web != _DEFAULT_WEB else CATEGORY_URLS.get(category, _DEFAULT_WEB),
        effective=_text(first, "effective"),
        expires=_text(first, "expires"),
        is_cancel=_text(root, "msgType") == "Cancel",
    )
    for info in infos:
        params = {
            _text(p, "valueName"): _text(p, "value") for p in info.findall(_CAP + "parameter")
        }
        level = params.get("alert_color") or "黃色"
        if category == "降雨" and params.get("severity_level"):
            level = params["severity_level"].replace(" ", "")
        if alert.is_cancel:
            level = "解除"
        areas = alert.areas.setdefault(level, [])
        areas += [a for a in (_text(area, "areaDesc") for area in info.findall(_CAP + "area")) if a]
    rank = {level: i for i, level in enumerate(LEVEL_ORDER)}
    alert.areas = dict(sorted(alert.areas.items(), key=lambda kv: rank.get(kv[0], len(rank))))
    return alert


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def format_alerts(alerts: list[Alert], region: str | None, now: str) -> str | None:
    """沒有符合的警報時回傳 None。`region` 比對 CAP 地區名稱（台 / 臺視為相同，`_affects`）。

    警戒區不一定是縣市（「恆春半島」、海域）：對不上縣市的另外列出，讓模型判斷和 `region`
    有沒有關係，不能當成沒有影響（#541）。
    """
    target = normalize_region(region) if region else None
    parts = [f"天氣警特報（查詢時間：{now}）", ""]
    shown = 0
    for alert in alerts:
        groups = {
            level: [a for a in areas if target is None or _affects(a, target)]
            for level, areas in alert.areas.items()
        }
        unplaced = [
            a
            for areas in alert.areas.values()
            for a in areas
            if target is not None and not _affects(a, target) and not _in_a_county(a)
        ]
        if target is not None and not any(groups.values()) and not unplaced:
            continue
        shown += 1
        parts.append(
            f"【{alert.category}】{alert.headline}{' — 已解除' if alert.is_cancel else ''}"
        )
        parts.append(f"生效：{fmt_time(alert.effective)} ~ {fmt_time(alert.expires)}")
        if alert.description:
            parts.append(f"說明：{_clip(alert.description, 1500)}")
        if alert.instruction:
            parts.append(f"注意：{_clip(alert.instruction, 500)}")
        for level, areas in groups.items():
            if not areas:
                continue
            text = "、".join(areas[:MAX_AREAS])
            if len(areas) > MAX_AREAS:
                text += f"...等共 {len(areas)} 個區域"
            label = level if alert.category == "降雨" or level == "解除" else f"{level}燈號"
            parts.append(f"{label}影響地區：{_clip(text, 1000)}")
        if unplaced:
            names = "、".join(dict.fromkeys(unplaced))
            parts.append(
                f"沒有寫明縣市的警戒區：{_clip(names, 1000)}（請判斷是否包含「{region}」）"
            )
        parts += [f"來源：{alert.web_url}", "---"]
    return "\n".join(parts) if shown else None


async def _load_cap(feed: NcdrFeed, entry: dict[str, Any]) -> Alert | None:
    """讀不到或解析失敗（例如 NCDR 回 `{"Warning": ...}`）時回傳 None，不影響其他警報。"""
    category = nested(entry, "category", "@term")
    try:
        async with feed.cap_slots:
            xml = await feed.get(nested(entry, "link", "@href"), timeout_s=CAP_TIMEOUT_S)
        return parse_cap(xml, category, nested(entry, "updated"))
    except (NcdrError, ValueError, ET.ParseError) as exc:
        log.warning("ncdr_cap_failed", category=category, error=type(exc).__name__)
        return None


async def _ncdr_alerts(feed: NcdrFeed, args: NcdrAlertsArgs) -> ToolResult:
    try:
        entries = await feed.entries()
    except NcdrError:
        return ToolResult("目前連不上 NCDR，無法取得天氣警特報，請稍後再試。", is_error=True)
    weather = [
        e
        for e in entries
        if is_weather_alert(nested(e, "author", "name"), nested(e, "category", "@term"))
        and nested(e, "link", "@href")
    ]
    loaded = await asyncio.gather(*(_load_cap(feed, e) for e in weather))
    alerts = sorted((a for a in loaded if a), key=lambda a: a.updated, reverse=True)
    if weather and not alerts:
        # feed 說有警報但一則都讀不到：不能回答「沒有警報」
        return ToolResult("目前無法取得天氣警特報的詳細內容，請稍後再試。", is_error=True)
    failed = len(weather) - len(alerts)
    # 讀不到的不能默默略過：使用者會以為只有這幾則（#151）。註明放在不可信區塊外面。
    note = f"\n（另有 {failed} 則警報讀取失敗，結果可能不完整。）" if failed else ""
    text = format_alerts(alerts, args.region, datetime.now(TAIWAN).strftime("%m/%d %H:%M"))
    if text is None:
        if args.region and alerts:
            if not _in_a_county(args.region):
                # 只有行政區（「淡水區」）對不上「新北市淡水區」：不能回答「沒有警報」
                return ToolResult(
                    f"看不出「{args.region}」在哪個縣市，無法確認有沒有警報。"
                    f"region 請用縣市名稱，可用值：{'、'.join(ALL_REGIONS)}{note}",
                    is_error=True,
                )
            return ToolResult(f"目前沒有影響「{args.region}」的天氣警特報。{note}")
        return ToolResult("目前沒有生效中的天氣警特報。")
    result = ToolResult.untrusted(
        text, source="NCDR 天氣警特報", sources=tuple(dict.fromkeys(a.web_url for a in alerts))
    )
    return replace(result, content=result.content + note)


def make_ncdr_alerts(feed: NcdrFeed) -> ToolSpec:
    async def run(args: NcdrAlertsArgs, ctx: ToolContext) -> ToolResult:
        return await _ncdr_alerts(feed, args)

    return ToolSpec(
        name="ncdr_alerts",
        description=(
            "Weather warnings in effect in Taiwan (typhoon, heavy rain, strong wind, cold, heat, "
            "fog, thunderstorm, high waves...), from the Central Weather Administration via NCDR."
        ),
        when_to_use=(
            "the user asks about warnings, or severe weather matters for their plans; it can be "
            "called together with cwa_forecast. Prefer it over web_search."
        ),
        when_not_to_use="ordinary forecasts: use cwa_forecast.",
        args_model=NcdrAlertsArgs,
        func=run,
        risk=Risk.READ_EXTERNAL,
        flag="tools.ncdr_alerts",
        timeout_s=30,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec | None:
    if deps.ncdr_proxy_url is None:
        log.warning("未設定 NCDR_PROXY_URL，不提供 ncdr_alerts")
        return None
    # 經 proxy 連 NCDR：用一般 session，netguard 的 resolver 會擋掉在內網的 proxy
    return make_ncdr_alerts(NcdrFeed(deps.http, deps.ncdr_proxy_url))
