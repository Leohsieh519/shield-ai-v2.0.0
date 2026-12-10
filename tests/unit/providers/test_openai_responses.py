"""openai_responses 適配器測試：本機 fake server 回放 SSE，不打真實 API。

事件格式依 OpenAI Responses API 文件與 openai-python 的型別（2026-12-10 查證）。
"""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.providers.adapters.openai_responses import OpenAIResponsesProvider, parse_event
from shield_ai.providers.base import (
    ChatChunk,
    ChatRequest,
    GenParams,
    Message,
    ProviderError,
    ProviderMeta,
    ToolCall,
    ToolCallDelta,
    ToolSchema,
    Usage,
)

KEY = "fake-test-key"  # 測試用的假金鑰；gitleaks:allow
REQUEST = ChatRequest(model="gpt-5-mini", messages=(Message("user", "hi"),))
SEEN = web.AppKey("seen", list[tuple[dict[str, str], Any]])
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

USAGE = {
    "input_tokens": 100,
    "input_tokens_details": {"cached_tokens": 80},
    "output_tokens": 30,
    "output_tokens_details": {"reasoning_tokens": 12},
    "total_tokens": 130,
}


def _event(kind: str, **fields: Any) -> str:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n"


def _done(*output: dict[str, Any], usage: Any = USAGE) -> str:
    response = {"status": "completed", "output": list(output), "usage": usage}
    return _event("response.completed", response=response)


def sse(*events: str) -> Handler:
    async def handler(request: web.Request) -> web.StreamResponse:
        request.app[SEEN].append((dict(request.headers), await request.json()))
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        for e in events:
            await resp.write(e.encode())
        return resp

    return handler


@pytest.fixture
async def serve() -> AsyncIterator[Callable[[Handler], Awaitable[tuple[Any, Any]]]]:
    servers: list[TestServer] = []
    sessions: list[aiohttp.ClientSession] = []

    async def start(handler: Handler) -> tuple[OpenAIResponsesProvider, Any]:
        app = web.Application()
        app[SEEN] = []
        app.router.add_post("/v1/responses", handler)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        servers.append(server)
        session = aiohttp.ClientSession()
        sessions.append(session)
        base = f"http://127.0.0.1:{server.port}/v1/"
        return OpenAIResponsesProvider(session, base_url=base, api_key=KEY), app[SEEN]

    yield start
    for s in sessions:
        await s.close()
    for srv in servers:
        await srv.close()


async def collect(
    provider: OpenAIResponsesProvider, request: ChatRequest = REQUEST
) -> list[ChatChunk]:
    return [c async for c in provider.stream(request)]


async def test_text_reasoning_and_usage(serve: Any) -> None:
    provider, seen = await serve(
        sse(
            _event("response.created", response={"status": "in_progress"}),
            ": keep-alive\n\n",
            _event("response.output_item.added", output_index=0, item={"type": "reasoning"}),
            _event("response.reasoning_summary_text.delta", output_index=0, delta="先想"),
            _event("response.reasoning_summary_text.delta", output_index=0, delta="一下"),
            _event("response.output_item.added", output_index=1, item={"type": "message"}),
            _event("response.output_text.delta", output_index=1, content_index=0, delta="你"),
            _event("response.output_text.delta", output_index=1, content_index=0, delta="好"),
            _done({"type": "reasoning"}, {"type": "message"}),
        )
    )
    chunks = await collect(provider)
    assert [c.reasoning_delta for c in chunks if c.reasoning_delta] == ["先想", "一下"]
    assert "".join(c.text_delta or "" for c in chunks) == "你好"
    assert [c.finish_reason for c in chunks if c.finish_reason] == ["stop"]
    assert [c.usage for c in chunks if c.usage] == [Usage(100, 30, 80, 12)]

    headers, body = seen[0]
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert body["stream"] is True
    assert body["store"] is False
    assert "previous_response_id" not in body
    assert body["input"] == [{"role": "user", "content": "hi"}]
    assert "tools" not in body
    assert "reasoning" not in body and "include" not in body


async def test_parallel_function_calls(serve: Any) -> None:
    def added(index: int, call_id: str, name: str) -> str:
        item = {"type": "function_call", "id": f"fc_{index}", "call_id": call_id, "name": name}
        return _event(
            "response.output_item.added", output_index=index, item=item | {"arguments": ""}
        )

    def args(index: int, delta: str) -> str:
        return _event("response.function_call_arguments.delta", output_index=index, delta=delta)

    provider, _ = await serve(
        sse(
            added(1, "call_a", "web_search"),
            args(1, '{"query":'),
            added(2, "call_b", "calculate"),
            args(1, ' "台中"}'),
            args(2, '{"expr": "1+1"}'),
            _done({"type": "reasoning"}, {"type": "function_call"}, {"type": "function_call"}),
        )
    )
    chunks = await collect(provider)
    deltas = [c.tool_call_delta for c in chunks if c.tool_call_delta]
    assert deltas[0] == ToolCallDelta(1, id="call_a", name="web_search")
    assert deltas[2] == ToolCallDelta(2, id="call_b", name="calculate")
    joined = {i: "".join(d.arguments_delta for d in deltas if d.index == i) for i in (1, 2)}
    assert json.loads(joined[1]) == {"query": "台中"}
    assert json.loads(joined[2]) == {"expr": "1+1"}
    assert [c.finish_reason for c in chunks if c.finish_reason] == ["tool_calls"]


def test_refusal_is_text() -> None:
    event = {"type": "response.refusal.delta", "output_index": 0, "delta": "不能幫忙"}
    assert [c.text_delta for c in parse_event(event)] == ["不能幫忙"]


@pytest.mark.parametrize(
    ("reason", "finish"), [("max_output_tokens", "length"), ("content_filter", "content_filter")]
)
def test_incomplete_maps_to_finish_reason(reason: str, finish: str) -> None:
    response = {"status": "incomplete", "incomplete_details": {"reason": reason}, "usage": USAGE}
    chunks = parse_event({"type": "response.incomplete", "response": response})
    assert [c.finish_reason for c in chunks if c.finish_reason] == [finish]
    assert [c.usage for c in chunks if c.usage] == [Usage(100, 30, 80, 12)]


def test_other_incomplete_reason_is_error() -> None:
    response = {"status": "incomplete", "incomplete_details": {"reason": "max_messages"}}
    with pytest.raises(ProviderError) as info:
        parse_event({"type": "response.incomplete", "response": response})
    assert not info.value.retryable


@pytest.mark.parametrize(
    ("code", "retryable"),
    [("server_error", True), ("rate_limit_exceeded", True), ("invalid_prompt", False)],
)
async def test_failed_and_error_events(serve: Any, code: str, retryable: bool) -> None:
    failed = {"status": "failed", "error": {"code": code, "message": f"bad {KEY}"}}
    provider, _ = await serve(sse(_event("response.failed", response=failed)))
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.retryable is retryable
    assert code in str(info.value)
    assert KEY not in str(info.value)

    with pytest.raises(ProviderError) as info:
        parse_event({"type": "error", "code": code, "message": "x", "param": None})
    assert info.value.retryable is retryable


@pytest.mark.parametrize(("status", "retryable"), [(400, False), (401, False), (429, True)])
async def test_http_errors(serve: Any, status: int, retryable: bool) -> None:
    async def handler(_: web.Request) -> web.Response:
        body = {"error": {"message": f"bad key {KEY}", "type": "invalid_request_error"}}
        return web.json_response(body, status=status)

    provider, _ = await serve(handler)
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.status == status
    assert info.value.retryable is retryable
    assert KEY not in str(info.value)


async def test_connection_failure_is_retryable() -> None:
    async with aiohttp.ClientSession() as session:
        provider = OpenAIResponsesProvider(session, base_url="http://127.0.0.1:9", api_key=KEY)
        with pytest.raises(ProviderError) as info:
            await collect(provider)
    assert info.value.retryable
    assert KEY not in repr(provider)


async def test_payload_for_tool_conversation(serve: Any) -> None:
    provider, seen = await serve(sse(_done({"type": "message"})))
    request = ChatRequest(
        model="gpt-5-mini",
        messages=(
            Message("system", "你是輝盾"),
            Message("user", "台中天氣？"),
            Message(
                "assistant",
                "",
                tool_calls=(ToolCall("call_a", "web_search", '{"query": "台中"}'),),
                reasoning="要先搜尋",
            ),
            Message("tool", "晴", tool_call_id="call_a"),
            Message("assistant", "晴天", tool_calls=(ToolCall("call_b", "calculate", "{}"),)),
            Message("tool", "2", tool_call_id="call_b"),
        ),
        tools=(ToolSchema("web_search", "搜尋", {"type": "object", "properties": {}}),),
        tool_choice="web_search",
        params=GenParams(temperature=0.5, max_tokens=1, reasoning_effort="low"),
    )
    await collect(provider, request)
    body = seen[0][1]
    assert body["input"] == [
        {"role": "system", "content": "你是輝盾"},
        {"role": "user", "content": "台中天氣？"},
        {
            "type": "function_call",
            "call_id": "call_a",
            "name": "web_search",
            "arguments": '{"query": "台中"}',
        },
        {"type": "function_call_output", "call_id": "call_a", "output": "晴"},
        {"role": "assistant", "content": "晴天"},
        {"type": "function_call", "call_id": "call_b", "name": "calculate", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_b", "output": "2"},
    ]
    assert body["tools"] == [
        {
            "type": "function",
            "name": "web_search",
            "description": "搜尋",
            "parameters": {"type": "object", "properties": {}},
            "strict": False,
        }
    ]
    assert body["tool_choice"] == {"type": "function", "name": "web_search"}
    assert body["temperature"] == 0.5
    assert body["max_output_tokens"] == 16  # 低於 16 會 400
    assert body["reasoning"] == {"effort": "low", "summary": "auto"}
    assert body["include"] == ["reasoning.encrypted_content"]


REASONING = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [{"type": "summary_text", "text": "先查"}],
    "encrypted_content": "密文",
}


async def test_encrypted_reasoning_is_sent_back_next_step(serve: Any) -> None:
    """上一步的加密 reasoning item 原樣放回下一步的 input，排在 function_call 前面（#149）。"""
    call = {"type": "function_call", "call_id": "call_a", "name": "now", "arguments": "{}"}
    provider, seen = await serve(
        sse(
            _event("response.output_item.added", output_index=1, item=call),
            # 沒有密文的 reasoning item（沒要 include 時）送回會 400，不帶
            _done({"type": "reasoning", "id": "rs_0", "summary": []}, REASONING, call),
        )
    )
    params = GenParams(reasoning_effort="low")
    chunks = await collect(provider, ChatRequest("gpt-5-mini", REQUEST.messages, params=params))
    metas = [c.provider_meta for c in chunks if c.provider_meta]
    assert metas == [ProviderMeta("openai_responses", {"reasoning": [REASONING]})]
    assert "密文" not in repr(metas[0])
    assistant = Message(
        "assistant", "", tool_calls=(ToolCall("call_a", "now", "{}"),), provider_meta=metas[0]
    )
    tool = Message("tool", "三點", tool_call_id="call_a")
    await collect(
        provider, ChatRequest("gpt-5-mini", (*REQUEST.messages, assistant, tool), params=params)
    )
    assert seen[1][1]["input"] == [
        {"role": "user", "content": "hi"},
        REASONING,
        {"type": "function_call", "call_id": "call_a", "name": "now", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_a", "output": "三點"},
    ]


async def test_other_adapters_meta_is_ignored(serve: Any) -> None:
    """備援換到 OpenAI 時，別家的 meta 不送出（#149）。"""
    provider, seen = await serve(sse(_done({"type": "message"})))
    foreign = ProviderMeta("anthropic", {"reasoning": [REASONING]})
    assistant = Message("assistant", "好", provider_meta=foreign)
    await collect(provider, ChatRequest("gpt-5-mini", (*REQUEST.messages, assistant)))
    assert seen[0][1]["input"] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "好"},
    ]


async def test_invalid_json_is_retryable(serve: Any) -> None:
    # #151：串流中途某行不是合法 JSON（例如被截斷）→ 可重試的 ProviderError，不是 ValueError
    delta = _event("response.output_text.delta", output_index=0, content_index=0, delta="x")
    provider, _ = await serve(sse(delta, 'data: {"truncated\n\n'))
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.retryable
