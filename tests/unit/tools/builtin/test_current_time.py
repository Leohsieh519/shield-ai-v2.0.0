"""current_time 測試：用固定的假時間。"""

from datetime import UTC, datetime

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.tools.base import Risk, ToolContext
from shield_ai.tools.builtin.current_time import CurrentTimeArgs, describe, make_current_time

CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))


def test_describe_converts_to_taiwan_time() -> None:
    # UTC 12/6 16:30 是台灣 12/7（星期一）00:30，跨日也要正確
    text = describe(datetime(2026, 12, 6, 16, 30, 5, tzinfo=UTC))
    assert "2026 年 12 月 7 日（星期一）00:30:05" in text
    assert "2026-12-07T00:30:05+08:00" in text


async def test_tool_uses_injected_clock() -> None:
    spec = make_current_time(now=lambda: datetime(2026, 1, 4, 4, 0, tzinfo=UTC))
    assert spec.name == "current_time"
    assert spec.risk is Risk.NONE
    result = await spec.func(CurrentTimeArgs(), CTX)
    assert not result.is_error
    assert "2026 年 1 月 4 日（星期日）12:00:00" in result.content
