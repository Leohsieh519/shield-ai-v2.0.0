"""`current_time`：回傳現在的台灣時間（docs/06-skills-extensions-tools.md §1）。

使用者自訂時區是 P2 的 `/設定` 個人檔案（10 文件 §3），這裡先固定台灣時間。
台灣沒有夏令時間，用固定的 UTC+8 位移，不需要 `zoneinfo`
（Windows 上 `zoneinfo` 要另外安裝 `tzdata`）。
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING

from pydantic import BaseModel

from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

TAIWAN = timezone(timedelta(hours=8), "Asia/Taipei")
_WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


class CurrentTimeArgs(BaseModel):
    pass


def describe(now: datetime) -> str:
    local = now.astimezone(TAIWAN)
    return (
        f"現在是台灣時間 {local.year} 年 {local.month} 月 {local.day} 日"
        f"（星期{_WEEKDAYS[local.weekday()]}）{local:%H:%M:%S}，"
        f"ISO 8601：{local.isoformat(timespec='seconds')}"
    )


def make_current_time(now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> ToolSpec:
    """`now` 只給測試替換。"""

    async def run(args: CurrentTimeArgs, ctx: ToolContext) -> ToolResult:
        return ToolResult(describe(now()))

    return ToolSpec(
        name="current_time",
        description="Current time of day in Taiwan.",
        when_to_use=(
            "the exact time matters, e.g. what time it is now in Taiwan or another time zone."
        ),
        when_not_to_use=(
            "you only need today's date or weekday: it is already in the system prompt. Questions "
            "about today's news or prices: search directly."
        ),
        examples=(ToolExample("「現在倫敦幾點」", {}),),
        args_model=CurrentTimeArgs,
        func=run,
        risk=Risk.NONE,
        flag="tools.current_time",
        timeout_s=5,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_current_time()
