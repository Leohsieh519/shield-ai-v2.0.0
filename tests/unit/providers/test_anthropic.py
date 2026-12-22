"""anthropic 適配器測試：本機 fake server 回放 SSE，不打真實 API。

SSE 範例依 Anthropic Messages API 的串流格式（streaming、tool use、extended thinking）。
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.providers.adapters.anthropic import AnthropicProvider, StreamParser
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
from shield_ai.providers.catalog import default_adapters
from shield_ai.providers.vendors import VENDORS

KEY = "fake-test-key"  # 測試用的假金鑰；gitleaks:allow
REQUEST = ChatRequest(model="claude-sonnet-5-5", messages=(Message("user", "hi"),))
SEEN = web.AppKey("seen", list[tuple[dict[str, str], Any]])
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def _event(data: dict[str, Any]) -> str:
    return f"event: {data['type']}\ndata: {json.dumps(data)}\n\n"


def _start(**usage: int) -> str:
    base = {"input_tokens": 20, "output_tokens": 1} | usage
    return _event({"type": "message_start", "message": {"id": "msg_1", "usage": base}})


def _block(index: int, block: dict[str, Any]) -> str:
    return _event({"type": "content_block_start", "index": index, "content_block": block})


def _delta(index: int, delta: dict[str, Any]) -> str:
    return _event({"type": "content_block_delta", "index": index, "delta": delta})


def _stop(index: int) -> str:
    return _event({"type": "content_block_stop", "index": index})


def _end(reason: str, **usage: Any) -> list[str]:
    return [
        _event({"type": "message_delta", "delta": {"stop_reason": reason}, "usage": usage}),
        _event({"type": "message_stop"}),
    ]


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
async def serve() -> AsyncIterator[Callable[..., Awaitable[tuple[AnthropicProvider, Any]]]]:
    servers: list[TestServer] = []
    sessions: list[aiohttp.ClientSession] = []

    async def start(handler: Handler, **kwargs: Any) -> tuple[AnthropicProvider, Any]:
        app = web.Application()
        app[SEEN] = []
        app.router.add_post("/v1/messages", handler)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        servers.append(server)
        session = aiohttp.ClientSession()
        sessions.append(session)
        base = f"http://127.0.0.1:{server.port}/"
        return AnthropicProvider(session, base_url=base, api_key=KEY, **kwargs), app[SEEN]

    yield start
    for s in sessions:
        await s.close()
    for srv in servers:
        await srv.close()


async def collect(provider: AnthropicProvider, request: ChatRequest = REQUEST) -> list[ChatChunk]:
    return [c async for c in provider.stream(request)]


async def test_plain_text_with_usage_and_ping(serve: Any) -> None:
    provider, seen = await serve(
        sse(
            _start(cache_read_input_tokens=80, cache_creation_input_tokens=10),
            _block(0, {"type": "text", "text": ""}),
            _event({"type": "ping"}),
            _delta(0, {"type": "text_delta", "text": "你"}),
            _delta(0, {"type": "text_delta", "text": "好"}),
            _stop(0),
            *_end("end_turn", output_tokens=30),
        )
    )
    chunks = await collect(provider)
    assert "".join(c.text_delta or "" for c in chunks) == "你好"
    assert [c.finish_reason for c in chunks if c.finish_reason] == ["stop"]
    # input 含快取讀寫（20 + 80 + 10），只回一次用量
    assert [c.usage for c in chunks if c.usage] == [Usage(110, 30, 80, 0)]

    headers, body = seen[0]
    assert headers["x-api-key"] == KEY
    assert headers["anthropic-version"] == "2023-06-01"
    assert "Authorization" not in headers
    assert body["stream"] is True
    assert body["max_tokens"] == 32000
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["messages"] == [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    assert "tools" not in body and "thinking" not in body and "system" not in body


async def test_thinking_is_split_from_text(serve: Any) -> None:
    provider, seen = await serve(
        sse(
            _start(),
            _block(0, {"type": "thinking", "thinking": ""}),
            _delta(0, {"type": "thinking_delta", "thinking": "先想"}),
            _delta(0, {"type": "thinking_delta", "thinking": "一下"}),
            _delta(0, {"type": "signature_delta", "signature": "sig"}),
            _stop(0),
            _block(1, {"type": "text", "text": ""}),
            _delta(1, {"type": "text_delta", "text": "答案"}),
            _stop(1),
            *_end("end_turn", output_tokens=50, output_tokens_details={"thinking_tokens": 40}),
        )
    )
    request = ChatRequest(
        model="claude-opus-5-5",
        messages=(Message("user", "hi"),),
        params=GenParams(max_tokens=2000, reasoning_effort="low"),
    )
    chunks = await collect(provider, request)
    assert [c.reasoning_delta for c in chunks if c.reasoning_delta] == ["先想", "一下"]
    assert [c.text_delta for c in chunks if c.text_delta] == ["答案"]
    assert [c.usage for c in chunks if c.usage] == [Usage(20, 50, 0, 40)]

    body = seen[0][1]
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert body["output_config"] == {"effort": "low"}
    assert body["max_tokens"] == 2000


async def test_parallel_tool_calls(serve: Any) -> None:
    provider, _ = await serve(
        sse(
            _start(),
            _block(0, {"type": "text", "text": ""}),
            _delta(0, {"type": "text_delta", "text": "我查一下"}),
            _stop(0),
            _block(1, {"type": "tool_use", "id": "toolu_0", "name": "web_search", "input": {}}),
            _delta(1, {"type": "input_json_delta", "partial_json": ""}),
            _delta(1, {"type": "input_json_delta", "partial_json": '{"query":'}),
            _delta(1, {"type": "input_json_delta", "partial_json": ' "台中"}'}),
            _stop(1),
            _block(2, {"type": "tool_use", "id": "toolu_1", "name": "now", "input": {}}),
            _stop(2),
            *_end("tool_use", output_tokens=40),
        )
    )
    chunks = await collect(provider)
    deltas = [c.tool_call_delta for c in chunks if c.tool_call_delta]
    assert deltas[0] == ToolCallDelta(0, id="toolu_0", name="web_search")
    assert ToolCallDelta(1, id="toolu_1", name="now") in deltas
    args = {i: "".join(d.arguments_delta for d in deltas if d.index == i) for i in (0, 1)}
    assert json.loads(args[0]) == {"query": "台中"}
    assert json.loads(args[1]) == {}  # 沒有參數的工具補上空物件
    assert [c.finish_reason for c in chunks if c.finish_reason] == ["tool_calls"]


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("max_tokens", "length"),
        ("model_context_window_exceeded", "length"),
        ("tool_use", "tool_calls"),
        ("refusal", "content_filter"),
    ],
)
def test_stop_reasons(reason: str, expected: str) -> None:
    event = {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {}}
    chunks = StreamParser().feed(event)
    assert [c.finish_reason for c in chunks if c.finish_reason] == [expected]


@pytest.mark.parametrize(
    ("kind", "retryable"),
    [("overloaded_error", True), ("api_error", True), ("invalid_request_error", False)],
)
async def test_midstream_error_event(serve: Any, kind: str, retryable: bool) -> None:
    error = {"type": "error", "error": {"type": kind, "message": f"bad {KEY}"}}
    provider, _ = await serve(sse(_start(), _event(error)))
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.retryable is retryable
    assert kind in str(info.value)
    assert KEY not in str(info.value)


@pytest.mark.parametrize("body", [{"error": f"overloaded {KEY}"}, ["壞掉"]])
async def test_http_error_body_is_not_an_object(serve: Any, body: Any) -> None:
    async def handler(_: web.Request) -> web.Response:
        return web.json_response(body, status=529)

    provider, _ = await serve(handler)
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.retryable and str(info.value) == "供應商回應 HTTP 529"


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(400, False), (401, False), (403, False), (404, False), (429, True), (500, True), (529, True)],
)
async def test_http_errors(serve: Any, status: int, retryable: bool) -> None:
    async def handler(_: web.Request) -> web.Response:
        body = {"type": "error", "error": {"type": "some_error", "message": f"bad key {KEY}"}}
        return web.json_response(body, status=status)

    provider, _ = await serve(handler)
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.status == status
    assert info.value.retryable is retryable
    assert KEY not in str(info.value)
    assert "some_error" in str(info.value)


async def test_read_timeout_is_retryable(serve: Any) -> None:
    async def slow(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse()
        await resp.prepare(request)
        await asyncio.sleep(1)
        return resp

    provider, _ = await serve(slow, read_timeout_s=0.1)
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.retryable


async def test_connection_failure_is_retryable() -> None:
    async with aiohttp.ClientSession() as session:
        provider = AnthropicProvider(session, base_url="http://127.0.0.1:9", api_key=KEY)
        with pytest.raises(ProviderError) as info:
            await collect(provider)
    assert info.value.retryable
    assert KEY not in str(info.value)
    assert KEY not in repr(provider)


async def test_payload_for_tool_conversation(serve: Any) -> None:
    provider, seen = await serve(sse(_start(), *_end("end_turn")))
    request = ChatRequest(
        model="claude-sonnet-5-5",
        messages=(
            Message("system", "你是輝盾"),
            Message("user", "台中天氣？"),
            Message(
                "assistant",
                "",
                tool_calls=(
                    ToolCall("t0", "web_search", '{"query": "台中"}'),
                    ToolCall("t1", "now", ""),
                ),
                reasoning="要先搜尋",
            ),
            Message("tool", "晴", tool_call_id="t0"),
            Message("tool", "下午三點", tool_call_id="t1"),
            Message("system", "目前的計畫：回答天氣"),
        ),
        tools=(ToolSchema("web_search", "搜尋", {"type": "object", "properties": {}}),),
        tool_choice="web_search",
    )
    await collect(provider, request)
    body = seen[0][1]
    assert body["system"] == "你是輝盾"
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    # 思考內容沒有簽章，不送回；空的文字不送
    assert body["messages"][1]["content"] == [
        {"type": "tool_use", "id": "t0", "name": "web_search", "input": {"query": "台中"}},
        {"type": "tool_use", "id": "t1", "name": "now", "input": {}},
    ]
    # 同一輪的 tool_result 合併成一則 user 訊息，對話中途的 system 接在後面
    assert body["messages"][2]["content"] == [
        {"type": "tool_result", "tool_use_id": "t0", "content": "晴"},
        {"type": "tool_result", "tool_use_id": "t1", "content": "下午三點"},
        {"type": "text", "text": "目前的計畫：回答天氣"},
    ]
    assert body["tools"] == [
        {
            "name": "web_search",
            "description": "搜尋",
            "input_schema": {"type": "object", "properties": {}},
        }
    ]
    assert body["tool_choice"] == {"type": "tool", "name": "web_search"}


THINKING_STEP = (
    _start(),
    _block(0, {"type": "thinking", "thinking": "", "signature": ""}),
    _delta(0, {"type": "thinking_delta", "thinking": "先查"}),
    _delta(0, {"type": "signature_delta", "signature": "c2ln"}),
    _stop(0),
    _block(1, {"type": "redacted_thinking", "data": "密文"}),
    _stop(1),
    _block(2, {"type": "text", "text": ""}),
    _delta(2, {"type": "text_delta", "text": "我查一下"}),
    _stop(2),
    _block(3, {"type": "tool_use", "id": "toolu_0", "name": "web_search", "input": {}}),
    _delta(3, {"type": "input_json_delta", "partial_json": '{"query": "台中"}'}),
    _stop(3),
    *_end("tool_use", output_tokens=40),
)
TOOLS = (ToolSchema("web_search", "搜尋", {"type": "object", "properties": {}}),)
HISTORY = (Message("system", "你是輝盾"), Message("user", "台中天氣？"))


def _assistant(chunks: list[ChatChunk]) -> Message:
    """照 agent loop 的方式把一步的串流組成 assistant 訊息。"""
    deltas = [c.tool_call_delta for c in chunks if c.tool_call_delta]
    calls = tuple(
        ToolCall(
            next(d.id for d in deltas if d.index == i and d.id),
            next(d.name for d in deltas if d.index == i and d.name),
            "".join(d.arguments_delta for d in deltas if d.index == i),
        )
        for i in sorted({d.index for d in deltas})
    )
    meta = [c.provider_meta for c in chunks if c.provider_meta]
    text = "".join(c.text_delta or "" for c in chunks)
    return Message("assistant", text, tool_calls=calls, provider_meta=meta[-1] if meta else None)


async def test_thinking_blocks_are_sent_back_next_step(serve: Any) -> None:
    """上一步的 thinking 區塊連同簽章（含 redacted_thinking）原樣出現在下一步的請求（#149）。"""
    provider, seen = await serve(sse(*THINKING_STEP))
    first = ChatRequest("claude-opus-5-5", HISTORY, tools=TOOLS)
    assistant = _assistant(await collect(provider, first))
    assert "c2ln" not in repr(assistant)  # 簽章、密文不進 repr（日誌）
    tool = Message("tool", "晴", tool_call_id="toolu_0")
    await collect(
        provider, ChatRequest("claude-opus-5-5", (*HISTORY, assistant, tool), tools=TOOLS)
    )
    assert seen[1][1]["messages"][:1] == seen[0][1]["messages"]
    assert seen[1][1]["messages"][1] == {
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "先查", "signature": "c2ln"},
            {"type": "redacted_thinking", "data": "密文"},
            {"type": "text", "text": "我查一下"},
            {"type": "tool_use", "id": "toolu_0", "name": "web_search", "input": {"query": "台中"}},
        ],
    }


async def test_thinking_not_sent_back_when_prefix_changed(serve: Any) -> None:
    """計畫提示只附在當次請求的尾端，下一步就不見了：簽章綁定的前綴變了，不送這則的 thinking，
    退回沒有 thinking 的做法，避免 400（#149）。"""
    provider, seen = await serve(sse(*THINKING_STEP))
    plan = Message("system", "目前的計畫：查天氣")
    assistant = _assistant(await collect(provider, ChatRequest("m", (*HISTORY, plan), tools=TOOLS)))
    tool = Message("tool", "晴", tool_call_id="toolu_0")
    await collect(provider, ChatRequest("m", (*HISTORY, assistant, tool, plan), tools=TOOLS))
    assert seen[1][1]["messages"][1]["content"] == [
        {"type": "text", "text": "我查一下"},
        {"type": "tool_use", "id": "toolu_0", "name": "web_search", "input": {"query": "台中"}},
    ]


async def test_other_adapters_meta_is_ignored(serve: Any) -> None:
    """備援換到 Anthropic 時，別家的 meta 不送出（#149）。"""
    provider, seen = await serve(sse(_start(), *_end("end_turn")))
    foreign = ProviderMeta("openai_responses", {"content": [{"type": "text", "text": "別家"}]})
    assistant = Message("assistant", "好", provider_meta=foreign)
    await collect(provider, ChatRequest("m", (Message("user", "hi"), assistant)))
    assert seen[0][1]["messages"][1]["content"] == [{"type": "text", "text": "好"}]


def test_no_meta_without_thinking() -> None:
    parser = StreamParser()
    parser.feed({"type": "content_block_start", "index": 0, "content_block": {"type": "text"}})
    chunks = parser.feed({"type": "message_delta", "delta": {"stop_reason": "end_turn"}})
    assert all(c.provider_meta is None for c in chunks)


@pytest.mark.parametrize(
    ("choice", "expected"),
    [("auto", {"type": "auto"}), ("none", {"type": "none"}), ("required", {"type": "any"})],
)
async def test_tool_choice(serve: Any, choice: str, expected: dict[str, str]) -> None:
    provider, seen = await serve(sse(_start(), *_end("end_turn")))
    tools = (ToolSchema("now", "現在時間", {"type": "object", "properties": {}}),)
    await collect(provider, ChatRequest("m", REQUEST.messages, tools=tools, tool_choice=choice))
    assert seen[0][1]["tool_choice"] == expected


async def test_vendor_adapter_is_registered() -> None:
    # /admin 新增內建廠商時用 vendor.adapter 找適配器
    async with aiohttp.ClientSession() as session:
        adapters = default_adapters(session)
    vendor = next(v for v in VENDORS if v.name == "anthropic")
    assert vendor.adapter == "anthropic"
    assert vendor.adapter in adapters


async def test_invalid_json_is_retryable(serve: Any) -> None:
    # #151：串流中途某行不是合法 JSON（例如被截斷）→ 可重試的 ProviderError，不是 ValueError
    provider, _ = await serve(sse(_start(), 'data: {"truncated\n\n'))
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.retryable


def test_effort_none_disables_thinking() -> None:
    """思考強度「關」（#115）：明確關閉，不送 effort。"""
    from shield_ai.providers.adapters.anthropic import build_payload

    request = ChatRequest(
        model="m", messages=(Message("user", "hi"),), params=GenParams(reasoning_effort="none")
    )
    body = build_payload(request)
    assert body["thinking"] == {"type": "disabled"}
    assert "output_config" not in body
