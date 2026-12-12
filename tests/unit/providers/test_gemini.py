"""gemini 適配器測試：本機 fake server 回放 SSE，不打真實 API。

SSE 範例依 Gemini API 文件的 `streamGenerateContent?alt=sse` 格式（GenerateContentResponse）。
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.providers.adapters.gemini import GeminiProvider, StreamParser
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
from shield_ai.providers.discovery import list_gemini_models

KEY = "fake-test-key"  # 測試用的假金鑰；gitleaks:allow
MODEL = "gemini-3-flash"
REQUEST = ChatRequest(model=MODEL, messages=(Message("user", "hi"),))
SEEN = web.AppKey("seen", list[tuple[str, dict[str, str], Any]])
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def _event(
    *parts: dict[str, Any], finish: str | None = None, usage: dict[str, Any] | None = None
) -> str:
    candidate: dict[str, Any] = {"content": {"role": "model", "parts": list(parts)}, "index": 0}
    if finish:
        candidate["finishReason"] = finish
    data: dict[str, Any] = {"candidates": [candidate], "modelVersion": MODEL}
    if usage:
        data["usageMetadata"] = usage
    return f"data: {json.dumps(data)}\r\n\r\n"


USAGE = {
    "promptTokenCount": 100,
    "candidatesTokenCount": 18,
    "thoughtsTokenCount": 12,
    "cachedContentTokenCount": 80,
    "totalTokenCount": 130,
}


def sse(*events: str) -> Handler:
    async def handler(request: web.Request) -> web.StreamResponse:
        request.app[SEEN].append((request.path_qs, dict(request.headers), await request.json()))
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        for e in events:
            await resp.write(e.encode())
        return resp

    return handler


@pytest.fixture
async def serve() -> AsyncIterator[Callable[..., Awaitable[tuple[GeminiProvider, Any]]]]:
    servers: list[TestServer] = []
    sessions: list[aiohttp.ClientSession] = []

    async def start(handler: Handler, **kwargs: Any) -> tuple[GeminiProvider, Any]:
        app = web.Application()
        app[SEEN] = []
        app.router.add_post("/v1beta/models/{name}", handler)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        servers.append(server)
        session = aiohttp.ClientSession()
        sessions.append(session)
        base = f"http://127.0.0.1:{server.port}/v1beta/"
        return GeminiProvider(session, base_url=base, api_key=KEY, **kwargs), app[SEEN]

    yield start
    for s in sessions:
        await s.close()
    for srv in servers:
        await srv.close()


async def collect(provider: GeminiProvider, request: ChatRequest = REQUEST) -> list[ChatChunk]:
    return [c async for c in provider.stream(request)]


async def test_plain_text_with_usage(serve: Any) -> None:
    provider, seen = await serve(
        sse(
            _event({"text": "你"}, usage={"promptTokenCount": 100}),
            _event({"text": "好"}, usage={"promptTokenCount": 100, "candidatesTokenCount": 9}),
            _event({"text": "", "thoughtSignature": "c2ln"}, finish="STOP", usage=USAGE),
        )
    )
    chunks = await collect(provider)
    assert "".join(c.text_delta or "" for c in chunks) == "你好"
    assert [c.finish_reason for c in chunks if c.finish_reason] == ["stop"]
    # 每個事件都帶累計用量，只回報最後一份；output 含思考的 token
    assert [c.usage for c in chunks if c.usage] == [Usage(100, 30, 80, 12)]

    path, headers, body = seen[0]
    assert path == f"/v1beta/models/{MODEL}:streamGenerateContent?alt=sse"
    assert headers["x-goog-api-key"] == KEY
    assert KEY not in path
    assert body["contents"] == [{"role": "user", "parts": [{"text": "hi"}]}]
    assert body["generationConfig"] == {"thinkingConfig": {"includeThoughts": True}}
    assert "tools" not in body and "toolConfig" not in body


async def test_thought_parts_become_reasoning(serve: Any) -> None:
    provider, _ = await serve(
        sse(
            _event({"text": "先想", "thought": True}),
            _event({"text": "一下", "thought": True}),
            _event({"text": "答案"}, finish="STOP"),
        )
    )
    chunks = await collect(provider)
    assert [c.reasoning_delta for c in chunks if c.reasoning_delta] == ["先想", "一下"]
    assert [c.text_delta for c in chunks if c.text_delta] == ["答案"]


async def test_parallel_function_calls(serve: Any) -> None:
    provider, _ = await serve(
        sse(
            _event(
                {
                    "functionCall": {"id": "a1", "name": "web_search", "args": {"query": "台中"}},
                    "thoughtSignature": "c2ln",
                },
                {"functionCall": {"id": "a2", "name": "calculate", "args": {"expression": "1+1"}}},
            ),
            _event({"text": ""}, finish="STOP", usage=USAGE),
        )
    )
    chunks = await collect(provider)
    deltas = [c.tool_call_delta for c in chunks if c.tool_call_delta]
    signature = ProviderMeta("gemini", {"thought_signature": "c2ln"})
    assert deltas == [
        ToolCallDelta(
            0,
            id="a1",
            name="web_search",
            arguments_delta='{"query": "台中"}',
            provider_meta=signature,
        ),
        ToolCallDelta(1, id="a2", name="calculate", arguments_delta='{"expression": "1+1"}'),
    ]
    # Gemini 呼叫工具時 finishReason 仍是 STOP
    assert [c.finish_reason for c in chunks if c.finish_reason] == ["tool_calls"]


async def test_thought_signature_is_sent_back_next_step(serve: Any) -> None:
    """上一步回的 thoughtSignature 原樣放回對應的 functionCall，不再送略過值（#149）。"""
    provider, seen = await serve(
        sse(
            _event(
                {
                    "functionCall": {"id": "a1", "name": "now", "args": {}},
                    "thoughtSignature": "c2ln",
                },
                {"functionCall": {"id": "a2", "name": "now", "args": {}}},
                finish="STOP",
            )
        )
    )
    deltas = [c.tool_call_delta for c in await collect(provider) if c.tool_call_delta]
    calls = tuple(
        ToolCall(d.id or "", d.name or "", d.arguments_delta, d.provider_meta) for d in deltas
    )
    request = ChatRequest(
        model=MODEL,
        messages=(
            Message("user", "幾點？"),
            Message("assistant", "", tool_calls=calls),
            Message("tool", "三點", tool_call_id="a1"),
            Message("tool", "三點", tool_call_id="a2"),
        ),
    )
    await collect(provider, request)
    parts = seen[1][2]["contents"][1]["parts"]
    assert parts == [
        {"functionCall": {"id": "a1", "name": "now", "args": {}}, "thoughtSignature": "c2ln"},
        {"functionCall": {"id": "a2", "name": "now", "args": {}}},
    ]


async def test_other_adapters_meta_falls_back_to_skip_value(serve: Any) -> None:
    """備援前由別家產生的 call：別家的 meta 不送出，改用略過值（#149）。"""
    provider, seen = await serve(sse(_event({"text": "ok"}, finish="STOP")))
    foreign = ProviderMeta("anthropic", {"thought_signature": "不是 Gemini 的"})
    request = ChatRequest(
        model=MODEL,
        messages=(
            Message("user", "幾點？"),
            Message("assistant", "", tool_calls=(ToolCall("a1", "now", "{}", foreign),)),
            Message("tool", "三點", tool_call_id="a1"),
        ),
    )
    await collect(provider, request)
    assert seen[0][2]["contents"][1]["parts"] == [
        {
            "functionCall": {"id": "a1", "name": "now", "args": {}},
            "thoughtSignature": "skip_thought_signature_validator",
        }
    ]


def test_function_call_without_id_gets_unique_id() -> None:
    parser = StreamParser()
    calls = [{"functionCall": {"name": "current_time"}}] * 2
    chunks = parser.feed({"candidates": [{"content": {"parts": calls}}]})
    deltas = [c.tool_call_delta for c in chunks if c.tool_call_delta]
    assert [(d.index, d.name, d.arguments_delta) for d in deltas] == [
        (0, "current_time", "{}"),
        (1, "current_time", "{}"),
    ]
    assert deltas[0].id and deltas[1].id and deltas[0].id != deltas[1].id


async def test_payload_for_tool_conversation(serve: Any) -> None:
    provider, seen = await serve(sse(_event({"text": "ok"}, finish="STOP")))
    schema = {
        "$defs": {"Step": {"properties": {"text": {"type": "string"}}, "type": "object"}},
        "properties": {"steps": {"items": {"$ref": "#/$defs/Step"}, "type": "array"}},
        "required": ["steps"],
        "title": "PlanArgs",
        "type": "object",
    }
    request = ChatRequest(
        model=MODEL,
        messages=(
            Message("system", "你是輝盾"),
            Message("user", "台中天氣？"),
            Message(
                "assistant",
                "我查一下",
                tool_calls=(
                    ToolCall("a1", "web_search", '{"query": "台中"}'),
                    ToolCall("a2", "plan", "不是 JSON"),
                ),
                reasoning="要先搜尋",
            ),
            Message("tool", "晴", tool_call_id="a1"),
            Message("tool", "參數不是合法的 JSON", tool_call_id="a2"),
            Message("system", "目前的計畫"),
        ),
        tools=(ToolSchema("plan", "更新計畫", schema),),
        tool_choice="plan",
        params=GenParams(temperature=0.2, max_tokens=256, reasoning_effort="low"),
    )
    await collect(provider, request)
    body = seen[0][2]
    assert body["systemInstruction"] == {"parts": [{"text": "你是輝盾"}, {"text": "目前的計畫"}]}
    assert body["contents"] == [
        {"role": "user", "parts": [{"text": "台中天氣？"}]},
        {
            "role": "model",
            "parts": [
                {"text": "我查一下"},
                {
                    "functionCall": {"id": "a1", "name": "web_search", "args": {"query": "台中"}},
                    "thoughtSignature": "skip_thought_signature_validator",
                },
                {"functionCall": {"id": "a2", "name": "plan", "args": {}}},
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "id": "a1",
                        "name": "web_search",
                        "response": {"output": "晴"},
                    }
                },
                {
                    "functionResponse": {
                        "id": "a2",
                        "name": "plan",
                        "response": {"output": "參數不是合法的 JSON"},
                    }
                },
            ],
        },
    ]
    # Pydantic 的 JSON Schema 原樣送出（$defs / $ref 不用展開）
    assert body["tools"] == [
        {
            "functionDeclarations": [
                {"name": "plan", "description": "更新計畫", "parametersJsonSchema": schema}
            ]
        }
    ]
    assert body["toolConfig"] == {
        "functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["plan"]}
    }
    assert body["generationConfig"] == {
        "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "LOW"},
        "temperature": 0.2,
        "maxOutputTokens": 256,
    }


@pytest.mark.parametrize(
    ("choice", "mode"), [("auto", "AUTO"), ("none", "NONE"), ("required", "ANY")]
)
async def test_tool_choice_modes(serve: Any, choice: str, mode: str) -> None:
    provider, seen = await serve(sse(_event({"text": "ok"}, finish="STOP")))
    tools = (ToolSchema("current_time", "時間", {"type": "object", "properties": {}}),)
    await collect(provider, ChatRequest(MODEL, REQUEST.messages, tools, choice))
    assert seen[0][2]["toolConfig"] == {"functionCallingConfig": {"mode": mode}}


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("STOP", "stop"),
        ("MAX_TOKENS", "length"),
        ("SAFETY", "content_filter"),
        ("RECITATION", "content_filter"),
        ("PROHIBITED_CONTENT", "content_filter"),
        ("SPII", "content_filter"),
    ],
)
async def test_finish_reasons(serve: Any, reason: str, expected: str) -> None:
    provider, _ = await serve(sse(_event({"text": "x"}, finish=reason)))
    assert [c.finish_reason for c in await collect(provider) if c.finish_reason] == [expected]


@pytest.mark.parametrize("reason", ["MALFORMED_FUNCTION_CALL", "OTHER"])
async def test_server_side_abort_is_retryable(serve: Any, reason: str) -> None:
    provider, _ = await serve(sse(_event({"text": "x"}, finish=reason)))
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.retryable


def test_blocked_prompt_is_content_filter() -> None:
    data = {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}, "usageMetadata": USAGE}
    parser = StreamParser()
    assert [c.finish_reason for c in parser.feed(data)] == ["content_filter"]
    assert [c.usage for c in parser.usage()] == [Usage(100, 30, 80, 12)]


def test_midstream_error_event() -> None:
    error = {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}
    with pytest.raises(ProviderError) as info:
        StreamParser().feed({"error": error})
    assert info.value.status == 503
    assert info.value.retryable


def _error_body(status: int, grpc: str, reason: str | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": status, "message": f"bad key {KEY}", "status": grpc}
    if reason:
        error["details"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]
    return {"error": error}


@pytest.mark.parametrize(
    ("status", "grpc", "retryable"),
    [
        (400, "INVALID_ARGUMENT", False),
        (403, "PERMISSION_DENIED", False),
        (404, "NOT_FOUND", False),
        (429, "RESOURCE_EXHAUSTED", True),
        (500, "INTERNAL", True),
        (503, "UNAVAILABLE", True),
    ],
)
async def test_http_errors(serve: Any, status: int, grpc: str, retryable: bool) -> None:
    async def handler(_: web.Request) -> web.Response:
        return web.json_response(_error_body(status, grpc), status=status)

    provider, _ = await serve(handler)
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.status == status
    assert info.value.retryable is retryable
    assert KEY not in str(info.value)
    assert grpc in str(info.value)


async def test_invalid_key_reported_as_401(serve: Any) -> None:
    # Gemini 的無效金鑰回 400 + API_KEY_INVALID；當成 401 讓 KeyPool 停用這把金鑰
    async def handler(_: web.Request) -> web.Response:
        body = _error_body(400, "INVALID_ARGUMENT", "API_KEY_INVALID")
        return web.json_response(body, status=400)

    provider, _ = await serve(handler)
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.status == 401
    assert not info.value.retryable
    assert "API_KEY_INVALID" in str(info.value)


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
        provider = GeminiProvider(session, base_url="http://127.0.0.1:9/v1beta", api_key=KEY)
        with pytest.raises(ProviderError) as info:
            await collect(provider)
    assert info.value.retryable
    assert KEY not in str(info.value)
    assert KEY not in repr(provider)


async def test_list_gemini_models() -> None:
    seen: list[web.Request] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(request)
        models = [
            {
                "name": "models/gemini-3-flash",
                "displayName": "Gemini 3 Flash",
                "supportedGenerationMethods": ["generateContent", "countTokens"],
            },
            {"name": "models/text-embedding-004", "supportedGenerationMethods": ["embedContent"]},
        ]
        return web.json_response({"models": models})

    app = web.Application()
    app.router.add_get("/v1beta/models", handler)
    async with TestServer(app, host="127.0.0.1") as server, aiohttp.ClientSession() as session:
        base = f"http://127.0.0.1:{server.port}/v1beta"
        found = await list_gemini_models(session, base_url=base, api_key=KEY)
    assert [(d.model_id, d.name) for d in found] == [("gemini-3-flash", "Gemini 3 Flash")]
    assert seen[0].headers["x-goog-api-key"] == KEY
    assert KEY not in seen[0].path_qs


async def test_invalid_json_is_retryable(serve: Any) -> None:
    # #151：串流中途某行不是合法 JSON（例如被截斷）→ 可重試的 ProviderError，不是 ValueError
    provider, _ = await serve(sse(_event({"text": "x"}), 'data: {"truncated\n\n'))
    with pytest.raises(ProviderError) as info:
        await collect(provider)
    assert info.value.retryable


def test_effort_none_uses_minimal_level() -> None:
    """Gemini 3 沒辦法完全關閉思考：「關」送最低的 MINIMAL（#115）。"""
    from shield_ai.providers.adapters.gemini import build_payload

    request = ChatRequest(
        model="m", messages=(Message("user", "hi"),), params=GenParams(reasoning_effort="none")
    )
    assert build_payload(request)["generationConfig"]["thinkingConfig"]["thinkingLevel"] == (
        "MINIMAL"
    )
