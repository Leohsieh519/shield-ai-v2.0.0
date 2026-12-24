"""openai_chat 適配器測試：本機 fake server 回放 SSE，不打真實 API。

SSE 範例依 DeepSeek 官方文件的串流格式（create-chat-completion、thinking_mode）。
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.providers.adapters.openai_chat import (
    OpenAIChatProvider,
    ProviderError,
    XAIChatProvider,
    parse_chunk,
)
from shield_ai.providers.base import (
    ChatChunk,
    ChatRequest,
    GenParams,
    Message,
    ProviderMeta,
    ToolCall,
    ToolCallDelta,
    ToolSchema,
    Usage,
)
from shield_ai.providers.catalog import default_adapters
from shield_ai.providers.vendors import VENDORS
from shield_ai.storage.catalog import ProviderRecord

KEY = "fake-test-key"  # 測試用的假金鑰；gitleaks:allow
REQUEST = ChatRequest(model="deepseek-flash", messages=(Message("user", "hi"),))
SEEN = web.AppKey("seen", list[tuple[dict[str, str], Any]])
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def _event(delta: dict[str, Any], finish: str | None = None, usage: Any = None) -> str:
    data = {
        "id": "x",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        "usage": usage,
    }
    return f"data: {json.dumps(data)}\n\n"


USAGE = {
    "prompt_tokens": 100,
    "completion_tokens": 30,
    "total_tokens": 130,
    "prompt_cache_hit_tokens": 80,
    "prompt_cache_miss_tokens": 20,
    "completion_tokens_details": {"reasoning_tokens": 12},
}


def sse(*events: str, done: bool = True) -> Handler:
    async def handler(request: web.Request) -> web.StreamResponse:
        request.app[SEEN].append((dict(request.headers), await request.json()))
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        for e in events:
            await resp.write(e.encode())
        if done:
            await resp.write(b"data: [DONE]\n\n")
        return resp

    return handler


@pytest.fixture
async def serve() -> AsyncIterator[Callable[[Handler], Awaitable[tuple[OpenAIChatProvider, Any]]]]:
    servers: list[TestServer] = []
    sessions: list[aiohttp.ClientSession] = []

    async def start(
        handler: Handler, cls: type[OpenAIChatProvider] = OpenAIChatProvider, **kwargs: Any
    ) -> tuple[OpenAIChatProvider, Any]:
        app = web.Application()
        app[SEEN] = []
        app.router.add_post("/v1/chat/completions", handler)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        servers.append(server)
        session = aiohttp.ClientSession()
        sessions.append(session)
        base = f"http://127.0.0.1:{server.port}/v1/"
        return cls(session, base_url=base, api_key=KEY, **kwargs), app[SEEN]

    yield start
    for s in sessions:
        await s.close()
    for srv in servers:
        await srv.close()


async def collect(provider: OpenAIChatProvider, request: ChatRequest = REQUEST) -> list[ChatChunk]:
    return [c async for c in provider.stream(request)]


async def test_plain_text_with_usage_and_keepalive(serve: Any) -> None:
    provider, seen = await serve(
        sse(
            _event({"role": "assistant", "content": ""}),
            ": keep-alive\n\n",
            _event({"content": "你"}),
            _event({"content": "好"}),
            _event({"content": ""}, finish="stop", usage=USAGE),
        )
    )
    chunks = await collect(provider)
    assert "".join(c.text_delta or "" for c in chunks) == "你好"
    assert [c.finish_reason for c in chunks if c.finish_reason] == ["stop"]
    assert [c.usage for c in chunks if c.usage] == [Usage(100, 30, 80, 12)]

    headers, body = seen[0]
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert "tools" not in body


async def test_reasoning_comes_before_text(serve: Any) -> None:
    provider, _ = await serve(
        sse(
            _event({"reasoning_content": "先想"}),
            _event({"reasoning_content": "一下"}),
            _event({"content": "答案"}, finish="stop"),
        )
    )
    chunks = await collect(provider)
    assert [c.reasoning_delta for c in chunks if c.reasoning_delta] == ["先想", "一下"]
    assert [c.text_delta for c in chunks if c.text_delta] == ["答案"]


def _chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def test_openrouter_reasoning_details() -> None:
    # OpenRouter 串流的思考內容放在 delta.reasoning_details（文件 2026-12-06 查證）
    delta = {
        "reasoning_details": [
            {"type": "reasoning.text", "text": "先想"},
            {"type": "reasoning.encrypted", "data": "密文"},
            {"type": "reasoning.summary", "summary": "摘要"},
        ]
    }
    assert [c.reasoning_delta for c in parse_chunk(_chunk(delta))] == ["先想摘要"]


def test_reasoning_not_duplicated_when_both_fields_present() -> None:
    delta = {
        "reasoning_content": "先想",
        "reasoning_details": [{"type": "reasoning.text", "text": "先想"}],
    }
    assert [c.reasoning_delta for c in parse_chunk(_chunk(delta))] == ["先想"]


def test_openrouter_midstream_error_is_retryable() -> None:
    # OpenRouter 中途出錯時 HTTP 仍是 200，chunk 帶 finish_reason "error"
    with pytest.raises(ProviderError) as exc:
        parse_chunk(_chunk({}, finish="error"))
    assert exc.value.retryable


async def test_parallel_tool_call_fragments(serve: Any) -> None:
    def call(index: int, **kw: Any) -> dict[str, Any]:
        return {"tool_calls": [{"index": index, **kw}]}

    provider, _ = await serve(
        sse(
            _event(
                call(0, id="c0", type="function", function={"name": "web_search", "arguments": ""})
            ),
            _event(call(0, function={"arguments": '{"query":'})),
            _event(
                call(1, id="c1", type="function", function={"name": "calculate", "arguments": ""})
            ),
            _event(call(0, function={"arguments": ' "台中"}'})),
            _event(call(1, function={"arguments": '{"expr": "1+1"}'})),
            _event({}, finish="tool_calls", usage=USAGE),
        )
    )
    deltas = [c.tool_call_delta for c in await collect(provider) if c.tool_call_delta]
    assert deltas[0] == ToolCallDelta(0, id="c0", name="web_search")
    assert deltas[2] == ToolCallDelta(1, id="c1", name="calculate")
    args = {i: "".join(d.arguments_delta for d in deltas if d.index == i) for i in (0, 1)}
    assert json.loads(args[0]) == {"query": "台中"}
    assert json.loads(args[1]) == {"expr": "1+1"}


@pytest.mark.parametrize("reason", ["stop", "length", "tool_calls", "content_filter"])
async def test_standard_finish_reasons(serve: Any, reason: str) -> None:
    provider, _ = await serve(sse(_event({"content": "x"}, finish=reason)))
    assert [c.finish_reason for c in await collect(provider) if c.finish_reason] == [reason]


@pytest.mark.parametrize("reason", ["insufficient_system_resource", "aborted"])
async def test_server_side_abort_is_retryable(serve: Any, reason: str) -> None:
    provider, _ = await serve(sse(_event({"content": "x"}, finish=reason)))
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.retryable


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(400, False), (401, False), (402, False), (422, False), (429, True), (500, True), (503, True)],
)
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
    assert "invalid_request_error" in str(info.value)


@pytest.mark.parametrize("body", [{"code": "x", "error": f"too many requests {KEY}"}, ["壞掉"]])
async def test_http_error_body_is_not_an_object(serve: Any, body: Any) -> None:
    async def handler(_: web.Request) -> web.Response:
        return web.json_response(body, status=429)

    provider, _ = await serve(handler)
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.status == 429 and info.value.retryable
    assert str(info.value) == "供應商回應 HTTP 429"


def test_midstream_error_without_choices_is_retryable() -> None:
    with pytest.raises(ProviderError) as info:
        parse_chunk({"error": {"message": f"overloaded {KEY}", "code": 503}})
    assert info.value.retryable and KEY not in str(info.value)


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
        provider = OpenAIChatProvider(session, base_url="http://127.0.0.1:9", api_key=KEY)
        with pytest.raises(ProviderError) as info:
            await collect(provider)
    assert info.value.retryable
    assert KEY not in str(info.value)
    assert KEY not in repr(provider)


async def test_payload_for_tool_conversation(serve: Any) -> None:
    provider, seen = await serve(sse(_event({"content": "ok"}, finish="stop")))
    request = ChatRequest(
        model="deepseek-flash",
        messages=(
            Message("system", "你是輝盾"),
            Message("user", "台中天氣？"),
            Message(
                "assistant",
                "",
                tool_calls=(ToolCall("c0", "web_search", '{"query": "台中"}', META),),
                reasoning="要先搜尋",
                provider_meta=META,  # 備援前別家留下的 meta：不送出、不出錯（#149）
            ),
            Message("tool", "晴", tool_call_id="c0"),
        ),
        tools=(ToolSchema("web_search", "搜尋", {"type": "object", "properties": {}}),),
        tool_choice="web_search",
    )
    await collect(provider, request)
    body = seen[0][1]
    assistant = body["messages"][2]
    assert set(assistant) == {"role", "content", "tool_calls", "reasoning_content"}
    assert assistant["reasoning_content"] == "要先搜尋"
    assert assistant["tool_calls"] == [
        {
            "id": "c0",
            "type": "function",
            "function": {"name": "web_search", "arguments": '{"query": "台中"}'},
        }
    ]
    assert body["messages"][3] == {"role": "tool", "content": "晴", "tool_call_id": "c0"}
    assert body["tools"][0]["function"]["name"] == "web_search"
    assert body["tool_choice"] == {"type": "function", "function": {"name": "web_search"}}
    assert "reasoning_content" not in body["messages"][1]


META = ProviderMeta("anthropic", {"content": [{"type": "thinking", "signature": "c2ln"}]})


# ── xAI（05 §7.2）：SSE 依 docs.grok.com 的 chat-completions、reasoning、streaming 三頁範例 ──

XAI_USAGE = {
    "prompt_tokens": 32,
    "completion_tokens": 9,
    "total_tokens": 135,
    "prompt_tokens_details": {"text_tokens": 32, "cached_tokens": 6},
    "completion_tokens_details": {"reasoning_tokens": 94},
    "num_sources_used": 0,
}


def _xai_event(delta: dict[str, Any], usage: dict[str, Any], finish: str | None = None) -> str:
    data = {
        "id": "x",
        "object": "chat.completion.chunk",
        "model": "grok-4.7",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        "usage": usage,
        "system_fingerprint": "fp_x",
    }
    return f"data: {json.dumps(data)}\n\n"


async def test_xai_stream(serve: Any) -> None:
    # 文件的串流範例每個 chunk 都帶 usage（累計值）：只能算最後一次，不能加總
    early = {**XAI_USAGE, "completion_tokens": 0, "total_tokens": 40}
    provider, seen = await serve(
        sse(
            _xai_event({"role": "assistant", "reasoning_content": "先想"}, early),
            _xai_event({"reasoning_content": "一下"}, early),
            _xai_event({"content": "答案"}, XAI_USAGE),
            _xai_event({}, XAI_USAGE, finish="stop"),
        ),
        cls=XAIChatProvider,
    )
    chunks = await collect(provider)
    assert [c.reasoning_delta for c in chunks if c.reasoning_delta] == ["先想", "一下"]
    assert [c.text_delta for c in chunks if c.text_delta] == ["答案"]
    assert [c.finish_reason for c in chunks if c.finish_reason] == ["stop"]
    # completion_tokens 不含思考 token（32 + 9 + 94 = 135），輸出要算 9 + 94
    assert [c.usage for c in chunks if c.usage] == [Usage(32, 103, 6, 94)]
    assert seen[0][1]["stream_options"] == {"include_usage": True}


def test_xai_end_turn_is_stop() -> None:
    assert parse_chunk(_chunk({}, finish="end_turn")) == [ChatChunk(finish_reason="stop")]


async def test_xai_payload(serve: Any) -> None:
    provider, seen = await serve(sse(_event({"content": "ok"}, finish="stop")), cls=XAIChatProvider)
    request = ChatRequest(
        model="grok-4.7",
        messages=(
            Message("user", "台中天氣？"),
            Message(
                "assistant",
                "",
                tool_calls=(ToolCall("c0", "web_search", "{}", META),),
                reasoning="要先搜尋",
                provider_meta=META,
            ),
            Message("tool", "晴", tool_call_id="c0"),
        ),
        tools=(ToolSchema("web_search", "搜尋", {"type": "object", "properties": {}}),),
        params=GenParams(max_tokens=1, reasoning_effort="low"),
    )
    await collect(provider, request)
    body = seen[0][1]
    # 文件的請求格式沒有 reasoning_content；max_tokens 已 deprecated
    assert all("reasoning_content" not in m for m in body["messages"])
    assert body["max_completion_tokens"] == 1
    assert "max_tokens" not in body
    assert body["reasoning_effort"] == "low"
    assert body["tool_choice"] == "auto"
    assert body["messages"][1]["tool_calls"][0]["id"] == "c0"
    assert "c2ln" not in json.dumps(body)


async def test_max_output_is_sent_only_when_the_request_has_none(serve: Any) -> None:
    provider, seen = await serve(sse(), max_output=32_768)
    for params in (GenParams(), GenParams(max_tokens=1)):
        request = ChatRequest(model="m", messages=(Message("user", "嗨"),), params=params)
        assert [c async for c in provider.stream(request)] == []
    assert [body["max_tokens"] for _, body in seen] == [32_768, 1]


async def test_only_aither_asks_for_a_larger_output() -> None:
    """不指定時 Aither 只給 8192，整份報告會寫到一半被切掉（#581）。"""
    async with aiohttp.ClientSession() as http:
        make = default_adapters(http)["openai_chat"]
        sent = {
            name: make(ProviderRecord(1, name, "openai_chat", "https://x", None, True, {}), KEY)
            for name in ("aither", "deepseek", "my-own")
        }
    request = ChatRequest(model="m", messages=(Message("user", "嗨"),))
    limits = {n: p._payload(request).get("max_tokens") for n, p in sent.items()}  # type: ignore[attr-defined]
    assert limits == {"aither": 32_768, "deepseek": None, "my-own": None}


async def test_xai_adapter_is_registered() -> None:
    vendor = next(v for v in VENDORS if v.name == "xai")
    assert vendor.adapter == "xai"
    record = ProviderRecord(1, "xai", "xai", vendor.base_url, vendor.key_env, True, {})
    async with aiohttp.ClientSession() as http:
        provider = default_adapters(http)["xai"](record, KEY)
    assert isinstance(provider, XAIChatProvider)


async def test_invalid_json_is_retryable(serve: Any) -> None:
    # #151：串流中途某行不是合法 JSON（例如被截斷）→ 可重試的 ProviderError，不是 ValueError
    provider, _ = await serve(sse(_event({"content": "x"}), 'data: {"truncated\n\n'))
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.retryable
