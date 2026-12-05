from collections.abc import AsyncIterator

from shield_ai.providers.base import (
    ChatChunk,
    ChatProvider,
    ChatRequest,
    Message,
    ToolCallDelta,
    Usage,
)


class FakeProvider:
    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        yield ChatChunk(reasoning_delta="想一下")
        yield ChatChunk(text_delta="好")
        yield ChatChunk(tool_call_delta=ToolCallDelta(0, id="c1", name="calc"))
        yield ChatChunk(tool_call_delta=ToolCallDelta(0, arguments_delta='{"x": 1}'))
        yield ChatChunk(usage=Usage(100, 20, cached_tokens=80, reasoning_tokens=5))
        yield ChatChunk(finish_reason="tool_calls")


async def test_chunks_cover_text_reasoning_tool_calls_usage_and_finish() -> None:
    provider: ChatProvider = FakeProvider()  # 靜態檢查：async generator 符合 Protocol
    request = ChatRequest(model="deepseek-chat", messages=(Message("user", "hi"),))
    chunks = [c async for c in provider.stream(request)]

    assert "".join(c.text_delta or "" for c in chunks) == "好"
    assert chunks[0].reasoning_delta == "想一下"
    args = "".join(c.tool_call_delta.arguments_delta for c in chunks if c.tool_call_delta)
    assert args == '{"x": 1}'
    assert chunks[4].usage == Usage(100, 20, 80, 5)
    assert chunks[-1].finish_reason == "tool_calls"
    assert request.tool_choice == "auto"
