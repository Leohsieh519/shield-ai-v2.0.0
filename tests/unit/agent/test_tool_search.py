"""`tool_search` 的比對：名稱、關鍵字、分組、說明；中文用兩字一組切詞。"""

import dataclasses

from pydantic import BaseModel

from shield_ai.agent.tool_search import MAX_RESULTS, search
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec


class NoArgs(BaseModel):
    pass


async def _run(args: NoArgs, ctx: ToolContext) -> ToolResult:
    return ToolResult("")


def spec(name: str, **fields: object) -> ToolSpec:
    base = ToolSpec(name=name, description="", args_model=NoArgs, func=_run, risk=Risk.NONE)
    return dataclasses.replace(base, loading="deferred", **fields)  # type: ignore[arg-type]


AIR = spec("air_quality", description="Air quality in Taiwan.", keywords=("空氣", "AQI"))
QUAKE = spec("earthquake", description="Recent earthquakes.", keywords=("地震",), group="taiwan")
STOCK = spec("stock_price", description="Taiwan stock quotes.", when_to_use="股價、成交量")


def test_matches_chinese_keywords_inside_a_sentence() -> None:
    assert search([AIR, QUAKE, STOCK], "台中明天的空氣品質") == [AIR]


def test_name_and_keywords_rank_above_description() -> None:
    # 「taiwan」三個都有（說明或分組），「地震」只有 earthquake 的關鍵字有
    assert search([AIR, QUAKE, STOCK], "taiwan 地震")[0] is QUAKE


def test_when_to_use_is_searched() -> None:
    assert search([AIR, QUAKE, STOCK], "台積電股價") == [STOCK]


def test_ties_keep_the_original_order() -> None:
    assert search([STOCK, AIR], "taiwan") == [STOCK, AIR]


def test_nothing_matches() -> None:
    assert search([AIR, QUAKE, STOCK], "幫我畫一隻貓") == []


def test_at_most_five_results() -> None:
    many = [spec(f"t{i}", keywords=("天氣",)) for i in range(MAX_RESULTS + 2)]
    assert len(search(many, "天氣")) == MAX_RESULTS
