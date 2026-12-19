"""delegate 的參數與工具宣告（06 §2.2）。"""

import pytest
from pydantic import ValidationError

from shield_ai.agent.delegate import AgentSpec, delegate_tool
from shield_ai.tools.base import Risk, ToolContext, ToolResult


def test_delegate_schema() -> None:
    async def unused(args: object, ctx: ToolContext) -> ToolResult:
        raise AssertionError

    agents = {
        name: AgentSpec(name=name, description=desc, model="fast", tools=[], max_steps=2)
        for name, desc in [("researcher", "查資料"), ("writer", "寫摘要")]
    }
    tool = delegate_tool(agents, unused)
    assert tool.name == "delegate" and tool.flag == "tools.delegate"
    assert tool.parallel_safe and tool.risk is Risk.NONE
    assert "researcher: 查資料" in tool.prompt and "writer: 寫摘要" in tool.prompt
    for invalid in [{"task": " "}, {"agent": ""}, {"model": "other"}, {"tools": ["extra"]}]:
        with pytest.raises(ValidationError):
            tool.args_model.model_validate({"agent": "writer", "task": "寫摘要", **invalid})
