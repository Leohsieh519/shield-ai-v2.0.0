"""Google Gemini API 的串流適配器（`streamGenerateContent?alt=sse`，05 §1.1）。

直接用 aiohttp 實作，不載入 `google-genai`。和統一格式的差異：

- 角色只有 `user` / `model`：`system` 放進 `systemInstruction`，`tool` 的結果是 `user` 的
  `functionResponse` part（同一批連續的結果合成一個 content，順序要在所有 `functionCall` 之後）。
- 工具參數 `functionCall.args` 是物件，不是 JSON 字串；一個 `functionCall` part 就是完整的 call。
- 工具 schema 用 `parametersJsonSchema` 直接送 Pydantic 產生的 JSON Schema
  （支援 `$defs` / `$ref`），不轉成 `parameters` 的 OpenAPI 子集。
- 思考內容是 `thought: true` 的 text part。
- `functionCall` part 的 `thoughtSignature` 放在 `ToolCall.provider_meta`，送回時原樣放回（#149）。
- `usageMetadata` 可能每個事件都帶（累計值），只在串流結束時回報最後一份，避免重複計算。

文件依據：Gemini API generateContent 參考、function calling、thinking、thought signatures、
API errors（2026-12-10 查證）。
"""

import json
import secrets
from collections.abc import AsyncIterator
from typing import Any

import aiohttp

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

_CONTENT_FILTER = frozenset(
    {
        "SAFETY",
        "RECITATION",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "IMAGE_SAFETY",
        "IMAGE_PROHIBITED_CONTENT",
        "IMAGE_RECITATION",
    }
)
_TOOL_MODES = {"auto": "AUTO", "none": "NONE", "required": "ANY"}
ADAPTER = "gemini"
# Gemini 3 之後，送回 functionCall 時必須帶原本的 thoughtSignature，否則 400。
# 沒有自己的簽章時（例如備援前由別家模型產生的 call）用官方文件列出的略過驗證值，
# 模型的推理品質可能略差。
_SKIP_SIGNATURE = "skip_thought_signature_validator"


def _args(arguments: str) -> dict[str, Any]:
    """`functionCall.args` 必須是物件；備援模型可能留下不合法的 JSON（工具執行器已經回報錯誤）。"""
    try:
        value = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _contents(messages: tuple[Message, ...]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """回傳 `(systemInstruction 的 parts, contents)`。"""
    system: list[dict[str, Any]] = []
    contents: list[dict[str, Any]] = []
    names: dict[str, str] = {}  # tool_call_id → 工具名稱（functionResponse 必須帶 name）
    for m in messages:
        if m.role == "system":
            system.append({"text": m.content})
            continue
        if m.role == "tool":
            assert m.tool_call_id is not None
            response = {
                "functionResponse": {
                    "id": m.tool_call_id,
                    "name": names[m.tool_call_id],
                    "response": {"output": m.content},
                }
            }
            last = contents[-1] if contents else None
            if last is not None and last["parts"] and "functionResponse" in last["parts"][0]:
                last["parts"].append(response)
            else:
                contents.append({"role": "user", "parts": [response]})
            continue
        parts: list[dict[str, Any]] = [{"text": m.content}] if m.content else []
        parts.extend(
            {"inlineData": {"mimeType": image.media_type, "data": image.base64()}}
            for image in m.images
        )
        for i, call in enumerate(m.tool_calls):
            names[call.id] = call.name
            function_call = {"id": call.id, "name": call.name, "args": _args(call.arguments)}
            part: dict[str, Any] = {"functionCall": function_call}
            meta = call.provider_meta
            if meta is not None and meta.adapter == ADAPTER:
                part["thoughtSignature"] = meta.data["thought_signature"]
            elif i == 0:  # 平行呼叫時簽章只在第一個 functionCall
                part["thoughtSignature"] = _SKIP_SIGNATURE
            parts.append(part)
        contents.append({"role": "model" if m.role == "assistant" else "user", "parts": parts})
    return system, contents


def build_payload(request: ChatRequest) -> dict[str, Any]:
    system, contents = _contents(request.messages)
    payload: dict[str, Any] = {"contents": contents}
    if system:
        payload["systemInstruction"] = {"parts": system}
    if request.tools:
        payload["tools"] = [
            {
                "functionDeclarations": [
                    {
                        "name": t.name,
                        "description": t.description,
                        "parametersJsonSchema": dict(t.parameters),
                    }
                    for t in request.tools
                ]
            }
        ]
        if request.tool_choice in _TOOL_MODES:
            config: dict[str, Any] = {"mode": _TOOL_MODES[request.tool_choice]}
        else:
            config = {"mode": "ANY", "allowedFunctionNames": [request.tool_choice]}
        payload["toolConfig"] = {"functionCallingConfig": config}
    params = request.params
    generation: dict[str, Any] = {"thinkingConfig": {"includeThoughts": True}}
    if params.temperature is not None:
        generation["temperature"] = params.temperature
    if params.max_tokens is not None:
        generation["maxOutputTokens"] = params.max_tokens
    if params.reasoning_effort is not None:
        # Gemini 3 沒辦法完全關閉思考，「關」用最低的 MINIMAL
        level = "minimal" if params.reasoning_effort == "none" else params.reasoning_effort
        generation["thinkingConfig"]["thinkingLevel"] = level.upper()
    payload["generationConfig"] = generation
    return payload


def _usage(data: dict[str, Any]) -> Usage:
    thoughts = data.get("thoughtsTokenCount", 0)
    return Usage(
        input_tokens=data.get("promptTokenCount", 0),
        # candidatesTokenCount 不含思考；統一格式的 output_tokens 包含 reasoning_tokens
        output_tokens=data.get("candidatesTokenCount", 0) + thoughts,
        cached_tokens=data.get("cachedContentTokenCount", 0),
        reasoning_tokens=thoughts,
    )


def _error(error: dict[str, Any], http_status: int) -> ProviderError:
    """訊息只放狀態碼與錯誤代碼；`message` 可能夾帶請求內容，不放。"""
    reasons = [d.get("reason") for d in error.get("details") or [] if isinstance(d, dict)]
    code = next((r for r in reasons if r), None) or error.get("status") or ""
    status = error.get("code") or http_status
    if "API_KEY_INVALID" in reasons:
        status = 401  # Gemini 的無效金鑰回 400；換成 401 讓 KeyPool 停用這把金鑰
    return ProviderError(
        f"供應商回應 HTTP {status} {str(code)[:64]}".rstrip(),
        status=status,
        retryable=status == 429 or status >= 500,
    )


class StreamParser:
    """一次請求的串流狀態：tool call 的編號、是否呼叫過工具、最後一份用量。"""

    __slots__ = ("_calls", "_usage")

    def __init__(self) -> None:
        self._calls = 0
        self._usage: dict[str, Any] | None = None

    def feed(self, data: dict[str, Any]) -> list[ChatChunk]:
        """把一個 SSE 事件（`GenerateContentResponse`）轉成零到多個 `ChatChunk`。"""
        if "error" in data:
            raise _error(data["error"], 500)
        if data.get("usageMetadata"):
            self._usage = data["usageMetadata"]
        chunks: list[ChatChunk] = []
        candidates = data.get("candidates") or []
        if not candidates and (data.get("promptFeedback") or {}).get("blockReason"):
            return [ChatChunk(finish_reason="content_filter")]
        for candidate in candidates[:1]:
            for part in (candidate.get("content") or {}).get("parts") or []:
                chunks.extend(self._part(part))
            if reason := candidate.get("finishReason"):
                chunks.append(ChatChunk(finish_reason=self._finish(reason)))
        return chunks

    def usage(self) -> list[ChatChunk]:
        return [] if self._usage is None else [ChatChunk(usage=_usage(self._usage))]

    def _part(self, part: dict[str, Any]) -> list[ChatChunk]:
        if part.get("thought"):
            return [ChatChunk(reasoning_delta=part["text"])] if part.get("text") else []
        if part.get("text"):
            return [ChatChunk(text_delta=part["text"])]
        if call := part.get("functionCall"):
            index = self._calls
            self._calls += 1
            # Gemini 3 起每個 call 都有 id；舊模型沒有時自己產生（functionResponse 要對得回名稱）
            call_id = call.get("id") or f"call_{secrets.token_hex(6)}"
            arguments = json.dumps(call.get("args") or {}, ensure_ascii=False)
            signature = part.get("thoughtSignature")
            delta = ToolCallDelta(
                index,
                id=call_id,
                name=call["name"],
                arguments_delta=arguments,
                provider_meta=ProviderMeta(ADAPTER, {"thought_signature": signature})
                if signature
                else None,
            )
            return [ChatChunk(tool_call_delta=delta)]
        return []  # 只帶 thoughtSignature 的空 part

    def _finish(self, reason: str) -> FinishReason:
        if reason == "STOP":
            return "tool_calls" if self._calls else "stop"
        if reason == "MAX_TOKENS":
            return "length"
        if reason in _CONTENT_FILTER:
            return "content_filter"
        # MALFORMED_FUNCTION_CALL、OTHER…：伺服器端中止，可以重試
        raise ProviderError(f"供應商中止回應（{reason}）", retryable=True)


async def _error_body(resp: aiohttp.ClientResponse) -> dict[str, Any]:
    try:
        error = (await resp.json(content_type=None)).get("error")
    except (ValueError, aiohttp.ClientError, AttributeError):
        return {}
    return error if isinstance(error, dict) else {}


class GeminiProvider:
    """一個供應商一個實例，共用呼叫端傳入的 `aiohttp.ClientSession`（連線池）。

    `base_url` 含 API 版本，例如 `https://generativelanguage.googleapis.com/v1beta`。
    金鑰放在 `x-goog-api-key` header，不放進 URL（URL 可能出現在日誌）。
    """

    __slots__ = ("_api_key", "_base_url", "_read_timeout_s", "_session")

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        base_url: str,
        api_key: str,
        read_timeout_s: float = 120,
    ) -> None:
        self._session = session
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._read_timeout_s = read_timeout_s

    def __repr__(self) -> str:
        return f"GeminiProvider(base_url={self._base_url!r})"

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        url = f"{self._base_url}/models/{request.model}:streamGenerateContent"
        headers = {"x-goog-api-key": self._api_key, "Accept": "text/event-stream"}
        # 思考模式可能很久才吐第一個字，所以只限制「兩次收到資料的間隔」，不限總時間。
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=self._read_timeout_s)
        parser = StreamParser()
        try:
            async with self._session.post(
                url,
                params={"alt": "sse"},
                json=build_payload(request),
                headers=headers,
                timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    raise _error(await _error_body(resp), resp.status)
                async for raw in resp.content:
                    line = raw.decode().strip()
                    if not line.startswith("data:"):
                        continue
                    for chunk in parser.feed(sse_json(line)):
                        yield chunk
        except TimeoutError as exc:
            raise ProviderError("供應商回應逾時", retryable=True) from exc
        except aiohttp.ClientError as exc:
            raise ProviderError(
                f"無法連線到供應商（{type(exc).__name__}）", retryable=True
            ) from exc
        for chunk in parser.usage():
            yield chunk
