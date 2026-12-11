"""OpenAI Responses API（`POST /v1/responses`）的串流適配器（05 §7.2）。

不使用伺服器端狀態：`store: false`、不送 `previous_response_id`，每次都送完整歷史，
和其他 `ChatProvider` 一樣。加密的 reasoning item 放在 `Message.provider_meta`，同一回合的
工具迴圈內原樣送回（#149）。
"""

from collections.abc import AsyncIterator
from typing import Any

import aiohttp

from shield_ai.providers.adapters.openai_chat import _error_code
from shield_ai.providers.base import (
    ChatChunk,
    ChatRequest,
    FinishReason,
    Message,
    ProviderError,
    ProviderMeta,
    ToolCallDelta,
    Usage,
    sse_json,
)

ADAPTER = "openai_responses"
MIN_OUTPUT_TOKENS = 16
"""`max_output_tokens` 低於 16 會回 400；`/admin` 的 🧪 測試送 1，所以補到 16。"""
# `response.failed` / `error` 事件裡可以重試的錯誤代碼，其他（invalid_prompt、圖片錯誤…）重試也沒用
_RETRYABLE_CODES = frozenset({"server_error", "rate_limit_exceeded"})
_INCOMPLETE_REASONS: dict[str, FinishReason] = {
    "max_output_tokens": "length",
    "content_filter": "content_filter",
}


def _input_items(messages: tuple[Message, ...]) -> list[dict[str, Any]]:
    """歷史轉成 input items：tool call 是 `function_call`，工具結果是 `function_call_output`。

    `Message.reasoning`（思考摘要）不送回：Responses 只接受原本的 reasoning item（含密文），
    放在 `provider_meta`，排在這則 assistant 的 message / function_call 前面。
    """
    items: list[dict[str, Any]] = []
    for m in messages:
        if m.role == "tool":
            items.append(
                {"type": "function_call_output", "call_id": m.tool_call_id, "output": m.content}
            )
            continue
        if m.provider_meta is not None and m.provider_meta.adapter == ADAPTER:
            items.extend(m.provider_meta.data["reasoning"])
        if m.images:
            # 有圖片時 content 改成 parts 陣列；沒有圖片時維持字串，請求和原本一樣
            content = [
                {"type": "input_text", "text": m.content},
                *({"type": "input_image", "image_url": image.data_uri()} for image in m.images),
            ]
            items.append({"role": m.role, "content": content})
        elif m.content or not m.tool_calls:
            items.append({"role": m.role, "content": m.content})
        items.extend(
            {"type": "function_call", "call_id": c.id, "name": c.name, "arguments": c.arguments}
            for c in m.tool_calls
        )
    return items


def build_payload(request: ChatRequest) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": request.model,
        "input": _input_items(request.messages),
        "stream": True,
        "store": False,
    }
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "name": t.name,
                "description": t.description,
                "parameters": dict(t.parameters),
                "strict": False,  # 工具參數由工具執行器的 Pydantic 驗證
            }
            for t in request.tools
        ]
        if request.tool_choice in ("auto", "none", "required"):
            payload["tool_choice"] = request.tool_choice
        else:
            payload["tool_choice"] = {"type": "function", "name": request.tool_choice}
    params = request.params
    if params.temperature is not None:
        payload["temperature"] = params.temperature
    if params.max_tokens is not None:
        payload["max_output_tokens"] = max(params.max_tokens, MIN_OUTPUT_TOKENS)
    if params.reasoning_effort is not None:
        # 不是思考模型時帶 `reasoning` 會 400，所以只有指定 effort 時才要摘要
        payload["reasoning"] = {"effort": params.reasoning_effort, "summary": "auto"}
        # `store: false` 時要拿到加密的 reasoning item，下一步才能原樣送回
        payload["include"] = ["reasoning.encrypted_content"]
    return payload


def _usage(data: dict[str, Any]) -> Usage:
    input_details = data.get("input_tokens_details") or {}
    output_details = data.get("output_tokens_details") or {}
    return Usage(
        input_tokens=data.get("input_tokens", 0),
        output_tokens=data.get("output_tokens", 0),
        cached_tokens=input_details.get("cached_tokens", 0) or 0,
        reasoning_tokens=output_details.get("reasoning_tokens", 0) or 0,
    )


def _failed(code: str | None) -> ProviderError:
    code = str(code or "unknown")[:64]
    return ProviderError(f"供應商回應失敗（{code}）", retryable=code in _RETRYABLE_CODES)


def _reasoning_meta(response: dict[str, Any]) -> list[ChatChunk]:
    """回應裡有密文的 reasoning item：用 `provider_meta` 帶出去。沒有密文的送回會 400
    （`store: false` 時伺服器找不到），所以不帶。"""
    items = [
        i
        for i in response.get("output") or []
        if i.get("type") == "reasoning" and i.get("encrypted_content")
    ]
    return [ChatChunk(provider_meta=ProviderMeta(ADAPTER, {"reasoning": items}))] if items else []


def parse_event(data: dict[str, Any]) -> list[ChatChunk]:
    """把一個 SSE 事件的 JSON 轉成零到多個 `ChatChunk`；沒用到的事件回空清單。"""
    kind = data.get("type")
    if kind in ("response.output_text.delta", "response.refusal.delta"):
        return [ChatChunk(text_delta=data["delta"])] if data.get("delta") else []
    if kind == "response.reasoning_summary_text.delta":
        return [ChatChunk(reasoning_delta=data["delta"])] if data.get("delta") else []
    if kind == "response.output_item.added":
        item = data.get("item") or {}
        if item.get("type") != "function_call":
            return []
        # 用 output_index 當 index：同一個回應裡 reasoning、message、function_call 共用編號
        delta = ToolCallDelta(
            index=data["output_index"],
            id=item.get("call_id"),
            name=item.get("name"),
            arguments_delta=item.get("arguments") or "",
        )
        return [ChatChunk(tool_call_delta=delta)]
    if kind == "response.function_call_arguments.delta":
        delta = ToolCallDelta(index=data["output_index"], arguments_delta=data.get("delta") or "")
        return [ChatChunk(tool_call_delta=delta)]
    if kind == "response.completed":
        response = data.get("response") or {}
        calls = any(i.get("type") == "function_call" for i in response.get("output") or [])
        chunks = _reasoning_meta(response)
        chunks.append(ChatChunk(finish_reason="tool_calls" if calls else "stop"))
        if response.get("usage"):
            chunks.append(ChatChunk(usage=_usage(response["usage"])))
        return chunks
    if kind == "response.incomplete":
        response = data.get("response") or {}
        reason = (response.get("incomplete_details") or {}).get("reason")
        finish = _INCOMPLETE_REASONS.get(str(reason))
        if finish is None:
            raise ProviderError(f"供應商回應不完整（{reason}）", retryable=False)
        chunks = [ChatChunk(finish_reason=finish)]
        if response.get("usage"):
            chunks.append(ChatChunk(usage=_usage(response["usage"])))
        return chunks
    if kind == "response.failed":
        raise _failed(((data.get("response") or {}).get("error") or {}).get("code"))
    if kind == "error":
        raise _failed(data.get("code"))
    return []


class OpenAIResponsesProvider:
    """一個供應商一個實例，共用呼叫端傳入的 `aiohttp.ClientSession`（連線池）。"""

    __slots__ = ("_api_key", "_read_timeout_s", "_session", "_url")

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        base_url: str,
        api_key: str,
        read_timeout_s: float = 120,
    ) -> None:
        self._session = session
        self._url = base_url.rstrip("/") + "/responses"
        self._api_key = api_key
        self._read_timeout_s = read_timeout_s

    def __repr__(self) -> str:
        return f"OpenAIResponsesProvider(url={self._url!r})"

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "text/event-stream",
        }
        # 思考模式可能很久才吐第一個字，所以只限制「兩次收到資料的間隔」，不限總時間。
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=self._read_timeout_s)
        try:
            async with self._session.post(
                self._url, json=build_payload(request), headers=headers, timeout=timeout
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
                        continue  # 空行、`event:` 行、`:` 開頭的 keep-alive 註解
                    for chunk in parse_event(sse_json(line)):
                        yield chunk
        except TimeoutError as exc:
            raise ProviderError("供應商回應逾時", retryable=True) from exc
        except aiohttp.ClientError as exc:
            raise ProviderError(
                f"無法連線到供應商（{type(exc).__name__}）", retryable=True
            ) from exc
