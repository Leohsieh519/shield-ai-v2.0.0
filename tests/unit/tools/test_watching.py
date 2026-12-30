"""監看來源的讀取（#586 PR E）。"""

from typing import Any

import pytest

from shield_ai.scheduler.source import Source, SourceError
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.builtin.fetch_url import FetchUrlArgs
from shield_ai.tools.pages import PageCache
from shield_ai.tools.taiwan.ncdr_alerts import NcdrAlertsArgs
from shield_ai.tools.watching import NEEDS_SCRIPT, PARTIAL, UNAVAILABLE, SourceReader

ALERTS = Source(kind="alerts", target="")
PAGE = Source(kind="page", target="https://example.com/a")


class FakeFlags:
    def __init__(self) -> None:
        self.on = True

    async def enabled(self, key: str, **_: Any) -> bool:
        return self.on


class World:
    def __init__(self) -> None:
        self.flags = FakeFlags()
        self.result = ToolResult("")
        self.args: list[Any] = []
        self.sessions: list[str] = []
        self.pages = PageCache()
        self.reader = SourceReader(self.flags, self.pages)  # type: ignore[arg-type]
        self.reader.tools = {
            name: ToolSpec(name, "", model, self.run, Risk.READ_EXTERNAL, flag=f"tools.{name}")
            for name, model in (("ncdr_alerts", NcdrAlertsArgs), ("fetch_url", FetchUrlArgs))
        }

    async def run(self, args: Any, ctx: ToolContext) -> ToolResult:
        self.args.append(args)
        self.sessions.append(ctx.session_id)
        return self.result


@pytest.fixture
def world() -> World:
    return World()


async def test_query_time_is_not_a_change(world: World) -> None:
    seen = set()
    for now in ("12/24 10:00", "12/24 10:30"):
        text = f"天氣警特報（查詢時間：{now}）\n\n【降雨】大雨特報"
        world.result = ToolResult.untrusted(text, source="NCDR")
        seen.add(await world.reader.read(1, ALERTS))
    assert seen == {"天氣警特報\n\n【降雨】大雨特報"}
    assert world.args[0].region is None


async def test_page_uses_the_url(world: World) -> None:
    world.result = ToolResult.untrusted("內容", source=PAGE.target)
    assert await world.reader.read(1, PAGE) == "內容"
    assert world.pages.searched(world.sessions[0], PAGE.target)  # 不逐次送審（#691）
    assert world.args[0].url == PAGE.target


async def test_every_read_is_fresh(world: World) -> None:
    """同一個編號會讀到上一次暫存的網頁，永遠看不出內容有變（#623）。"""
    world.result = ToolResult.untrusted("內容", source=PAGE.target)
    await world.reader.read(1, PAGE)
    await world.reader.read(1, PAGE)
    assert len(set(world.sessions)) == 2


async def test_unreadable_sources(world: World) -> None:
    async def fails(source: Source) -> str:
        with pytest.raises(SourceError) as error:
            await world.reader.read(1, source)
        return str(error.value)

    world.result = ToolResult("網站回應 HTTP 404。", is_error=True)
    assert await fails(PAGE) == "網站回應 HTTP 404。"
    thin = "（頁面文字很少，可能是靠 JavaScript 顯示內容的網頁，fetch_url 讀不到完整內容。）"
    world.result = ToolResult.untrusted(thin, source=PAGE.target)
    assert await fails(PAGE) == NEEDS_SCRIPT
    # 少讀到的警報不能當成已經解除
    world.result = ToolResult("警報\n（另有 1 則警報讀取失敗，結果可能不完整。）")
    assert await fails(ALERTS) == PARTIAL
    # 沒有設定金鑰的工具、關閉的工具
    assert await fails(Source(kind="forecast", target="臺中市")) == UNAVAILABLE
    world.flags.on = False
    assert await fails(PAGE) == UNAVAILABLE
