"""OpenAI 相容 Chat Completions 的串流適配器（DeepSeek、Qwen、OpenRouter…）。

DeepSeek 的欄位差異見 docs/05-model-management.md §7；OpenRouter 見 §7.1；xAI 見 §7.4
（`XAIChatProvider`，適配器名稱 `xai`）。
"""

from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any, get_args

import aiohttp

from shield_ai.providers.base import (
    ChatChunk,
    ChatRequest,
    FinishReason,
    Message,
    ProviderError,
    ToolCallDelta,
    Usage,
    sse_json,
)

_FINISH_REASONS: frozenset[str] = frozenset(get_args(FinishReason))
# xAI 文件列出的 finish_reason 還有 end_turn（05 §7.4），意思和 stop 一樣
_FINISH_ALIASES = {"end_turn": "stop"}
# OpenRouter 的 reasoning_details 裡看得懂的類型與文字欄位；reasoning.encrypted 是密文，略過
_REASONING_DETAIL_FIELDS = {"reasoning.text": "text", "reasoning.summary": "summary"}


def _reasoning(delta: dict[str, Any]) -> str:
    """思考內容：DeepSeek 等用 `reasoning_content` 字串，OpenRouter 用 `reasoning_details` 陣列。"""
    if delta.get("reasoning_content"):
        return str(delta["reasoning_content"])
    parts = []
    for detail in delta.get("reasoning_details") or []:
        field = _REASONING_DETAIL_FIELDS.get(detail.get("type", ""))
        if field and detail.get(field):
            parts.append(str(detail[field]))
    return "".join(parts)


def _message_json(message: Message) -> dict[str, Any]:
    data: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.images:
        # 有圖片時 content 改成 parts 陣列；沒有圖片時維持字串，請求和原本一樣
        data["content"] = [
            {"type": "text", "text": message.content},
            *(
                {"type": "image_url", "image_url": {"url": image.data_uri()}}
                for image in message.images
            ),
        ]
    if message.tool_calls:
        data["tool_calls"] = [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
            for c in message.tool_calls
        ]
    if message.tool_call_id is not None:
        data["tool_call_id"] = message.tool_call_id
    if message.reasoning is not None:
        data["reasoning_content"] = message.reasoning
    return data


def build_payload(request: ChatRequest) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": request.model,
        "messages": [_message_json(m) for m in request.messages],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": dict(t.parameters),
                },
            }
            for t in request.tools
        ]
        if request.tool_choice in ("auto", "none", "required"):
            payload["tool_choice"] = request.tool_choice
        else:
            payload["tool_choice"] = {"type": "function", "function": {"name": request.tool_choice}}
    params = request.params
    if params.temperature is not None:
        payload["temperature"] = params.temperature
    if params.max_tokens is not None:
        payload["max_tokens"] = params.max_tokens
    if params.reasoning_effort is not None:
        payload["reasoning_effort"] = params.reasoning_effort
    return payload


def _usage(data: dict[str, Any]) -> Usage:
    prompt_details = data.get("prompt_tokens_details") or {}
    completion_details = data.get("completion_tokens_details") or {}
    cached = data.get("prompt_cache_hit_tokens", prompt_details.get("cached_tokens", 0))
    return Usage(
        input_tokens=data.get("prompt_tokens", 0),
        output_tokens=data.get("completion_tokens", 0),
        cached_tokens=cached or 0,
        reasoning_tokens=completion_details.get("reasoning_tokens", 0) or 0,
    )


def parse_chunk(data: dict[str, Any]) -> list[ChatChunk]:
    """把一個 SSE 事件的 JSON 轉成零到多個 `ChatChunk`。"""
    if data.get("error") and not data.get("choices"):
        # HTTP 200 之後才出錯：供應商用一個只有 `error` 的事件回報
        raise ProviderError("供應商中止回應（error）", retryable=True)
    chunks: list[ChatChunk] = []
    for choice in data.get("choices") or []:
        delta = choice.get("delta") or {}
        if reasoning := _reasoning(delta):
            chunks.append(ChatChunk(reasoning_delta=reasoning))
        if delta.get("content"):
            chunks.append(ChatChunk(text_delta=delta["content"]))
        for call in delta.get("tool_calls") or []:
            function = call.get("function") or {}
            chunks.append(
                ChatChunk(
                    tool_call_delta=ToolCallDelta(
                        index=call["index"],
                        id=call.get("id"),
                        name=function.get("name"),
                        arguments_delta=function.get("arguments") or "",
                    )
                )
            )
        reason = choice.get("finish_reason")
        reason = _FINISH_ALIASES.get(reason, reason)
        if reason in _FINISH_REASONS:
            chunks.append(ChatChunk(finish_reason=reason))
        elif reason is not None:
            # DeepSeek 的 insufficient_system_resource、aborted：伺服器端中止，可以重試
            raise ProviderError(f"供應商中止回應（{reason}）", retryable=True)
    if data.get("usage"):
        chunks.append(ChatChunk(usage=_usage(data["usage"])))
    return chunks


async def _error_code(resp: aiohttp.ClientResponse) -> str:
    try:
        body = await resp.json(content_type=None)
    except (ValueError, aiohttp.ClientError):
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return ""  # 有些供應商（例如 xAI）的 `error` 是一段文字，可能夾帶請求內容，不放
    code = error.get("code") or error.get("type") or ""
    return str(code)[:64]


class OpenAIChatProvider:
    """一個供應商一個實例，共用呼叫端傳入的 `aiohttp.ClientSession`（連線池）。"""

    __slots__ = ("_api_key", "_max_output", "_read_timeout_s", "_session", "_url")

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        base_url: str,
        api_key: str,
        read_timeout_s: float = 120,
        max_output: int | None = None,
    ) -> None:
        """`max_output`：請求沒有指定 `max_tokens` 時送這個值；None 是不送。"""
        self._session = session
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._api_key = api_key
        self._read_timeout_s = read_timeout_s
        self._max_output = max_output

    def __repr__(self) -> str:
        return f"{type(self).__name__}(url={self._url!r})"

    def _payload(self, request: ChatRequest) -> dict[str, Any]:
        payload = build_payload(request)
        if self._max_output is not None:
            payload.setdefault("max_tokens", self._max_output)
        return payload

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "text/event-stream",
        }
        # 思考模式可能很久才吐第一個字，所以只限制「兩次收到資料的間隔」，不限總時間。
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=self._read_timeout_s)
        try:
            async with self._session.post(
                self._url, json=self._payload(request), headers=headers, timeout=timeout
            ) as resp:
                if resp.status != 200:
                    code = await _error_code(resp)
                    raise ProviderError(
                        f"供應商回應 HTTP {resp.status} {code}".rstrip(),
                        status=resp.status,
                        retryable=resp.status == 429 or resp.status >= 500,
                    )
                async for raw in resp.content:
                    line = raw.decode().strip()
                    if not line.startswith("data:"):
                        continue  # 空行、`:` 開頭的 keep-alive 註解
                    body = line.removeprefix("data:").strip()
                    if body == "[DONE]":
                        return
                    for chunk in parse_chunk(sse_json(body)):
                        yield chunk
        except TimeoutError as exc:
            raise ProviderError("供應商回應逾時", retryable=True) from exc
        except aiohttp.ClientError as exc:
            raise ProviderError(
                f"無法連線到供應商（{type(exc).__name__}）", retryable=True
            ) from exc


class XAIChatProvider(OpenAIChatProvider):
    """xAI（Grok）的 Chat Completions：和 OpenAI 相容，只處理差異（05 §7.4）。"""

    __slots__ = ()

    def _payload(self, request: ChatRequest) -> dict[str, Any]:
        payload = build_payload(request)
        # 文件的請求格式沒有 reasoning_content，Chat Completions 也無法接續思考，所以不送回
        for message in payload["messages"]:
            message.pop("reasoning_content", None)
        # max_tokens 已標為 deprecated
        if "max_tokens" in payload:
            payload["max_completion_tokens"] = payload.pop("max_tokens")
        return payload

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        # 用量可能每個 chunk 都帶（累計值），agent loop 會把每個 usage 加總，所以只送最後一個。
        # completion_tokens 不含思考 token，要加回去，才和 Usage.output_tokens 的定義一致。
        usage: Usage | None = None
        async for chunk in super().stream(request):
            if chunk.usage is None:
                yield chunk
            else:
                usage = chunk.usage
        if usage is not None:
            output = usage.output_tokens + usage.reasoning_tokens
            yield ChatChunk(usage=replace(usage, output_tokens=output))
