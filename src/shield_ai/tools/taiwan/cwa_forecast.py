"""`cwa_forecast`：中央氣象署的縣市天氣預報（docs/06-skills-extensions-tools.md §2.1，從 v1 移植）。

- `36h`：今明 36 小時（F-C0032-001），有天氣、溫度、舒適度、降雨機率。
- `weekly`：一週（F-C0032-005），只有天氣與溫度。
- 縣市名稱的解析沿用 v1：台 / 臺都可以，可以只打一部分（「臺北」「屏東」）；沒填 = 六都。
  英文（Taichung）與簡體字也可以（`places`）。
- 結果是外部內容，一律包成 `untrusted`（01 §6.3）。錯誤都變成工具結果，讓模型自己決定下一步。
"""

from typing import TYPE_CHECKING, Any, Literal

import aiohttp
import structlog
from pydantic import BaseModel, Field

from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.taiwan.cwa import (
    CWA_BASE_URL,
    WEEKDAYS,
    CwaClient,
    CwaError,
    parse_time,
)
from shield_ai.tools.taiwan.places import ALL_REGIONS, MAJOR_CITIES, match_counties

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

log = structlog.get_logger(__name__)

# 期間 → (路徑, 額外參數, 快取秒數)
DATASETS: dict[str, tuple[str, dict[str, str], float]] = {
    "36h": ("/api/v1/rest/datastore/F-C0032-001", {}, 1800),
    "weekly": (
        "/fileapi/v1/opendataapi/F-C0032-005",
        {"downloadType": "WEB", "format": "JSON"},
        7200,
    ),
}


class CwaForecastArgs(BaseModel):
    region: str | None = Field(
        default=None,
        max_length=20,
        description="County or city in Chinese, e.g. 臺北市, 高雄 (台 / 臺 both work). "
        "Empty = the six special municipalities",
    )
    period: Literal["36h", "weekly"] = Field(
        default="36h",
        description="36h = today and tomorrow (with chance of rain, comfort); "
        "weekly = the next 7 days (weather and temperature only)",
    )


def match_regions(query: str | None) -> list[str]:
    """v1 的規則：完全相符優先，否則找包含這段文字的縣市。"""
    if not query:
        return list(MAJOR_CITIES)
    return match_counties(query)


def _span(slot: dict[str, Any]) -> str:
    start, end = parse_time(slot["startTime"]), parse_time(slot["endTime"])
    end_fmt = "%H:%M" if end.date() == start.date() else "%m/%d %H:%M"
    return f"{start:%m/%d}（{WEEKDAYS[start.weekday()]}）{start:%H:%M}–{end:{end_fmt}}"


def _value(elements: dict[str, list[dict[str, Any]]], element: str, i: int) -> str:
    slots = elements.get(element, [])
    return str(slots[i]["parameter"]["parameterName"]) if i < len(slots) else "?"


def format_forecast(locations: list[dict[str, Any]], regions: list[str], period: str) -> str:
    title = "36 小時預報" if period == "36h" else "一週預報"
    blocks: list[str] = []
    for loc in locations:
        name = loc["locationName"]
        if name not in regions:
            continue
        elements = {e["elementName"]: e["time"] for e in loc["weatherElement"]}
        lines = [f"{name} {title}"]
        for i, slot in enumerate(elements.get("Wx", [])):
            wx, low, high, ci, pop = (
                _value(elements, e, i) for e in ("Wx", "MinT", "MaxT", "CI", "PoP")
            )
            line = f"{_span(slot)}：{wx}，{low}–{high}°C"
            if period == "36h":
                line += f"，{ci}，降雨機率 {pop}%"
            lines.append(line)
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _locations(data: Any, period: str) -> list[dict[str, Any]]:
    if period == "36h":
        return list(data["records"]["location"])
    return list(data["cwaopendata"]["dataset"]["location"])


async def _forecast(client: CwaClient, args: CwaForecastArgs) -> ToolResult:
    regions = match_regions(args.region)
    if not regions:
        return ToolResult(
            f"找不到「{args.region}」。region 請用縣市名稱，可用值：{'、'.join(ALL_REGIONS)}",
            is_error=True,
        )
    path, params, ttl_s = DATASETS[args.period]
    try:
        data = await client.get(path, params, ttl_s=ttl_s)
        text = format_forecast(_locations(data, args.period), regions, args.period)
    except CwaError as exc:
        return ToolResult(str(exc), is_error=True)
    except (KeyError, TypeError, ValueError, IndexError):
        return ToolResult("中央氣象署回傳的資料格式無法解析，請稍後再試。", is_error=True)
    if not text:
        return ToolResult("目前沒有預報資料。")
    return ToolResult.untrusted(text, source=f"中央氣象署 {path.rsplit('/', 1)[-1]}")


def make_cwa_forecast(
    web: aiohttp.ClientSession, api_key: str, *, base_url: str = CWA_BASE_URL
) -> ToolSpec:
    """`web` 必須來自 `netguard.create_session()`，由呼叫端建立並負責關閉。"""
    client = CwaClient(web, api_key, base_url=base_url)

    async def run(args: CwaForecastArgs, ctx: ToolContext) -> ToolResult:
        return await _forecast(client, args)

    return ToolSpec(
        name="cwa_forecast",
        description=(
            "Taiwan weather forecast by county / city, from the Central Weather Administration."
        ),
        when_to_use=(
            "the user asks about the weather today, tomorrow, this weekend or next week, the chance"
            " of rain, or whether to bring an umbrella. period=36h for today or tomorrow (includes "
            "chance of rain), period=weekly for the weekend or next week."
        ),
        when_not_to_use="current conditions (temperature now, raining now): use cwa_observation.",
        examples=(
            ToolExample("「屏東明天會下雨嗎」", {"region": "屏東縣", "period": "36h"}),
            ToolExample("「下週台南天氣如何」", {"region": "臺南市", "period": "weekly"}),
        ),
        args_model=CwaForecastArgs,
        func=run,
        risk=Risk.READ_EXTERNAL,
        flag="tools.cwa_forecast",
        timeout_s=20,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec | None:
    if deps.cwa_key is None:
        log.warning("未設定 CWA_API_KEY，不提供 cwa_forecast")
        return None
    return make_cwa_forecast(deps.web, deps.cwa_key)
