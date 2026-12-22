"""Anthropic Messages API 的串流適配器（Claude）。

和 OpenAI 相容格式的差異見 docs/05-model-management.md §7.3。直接用 aiohttp，不載入官方 SDK
（docs/09 §3.2）。
"""

import hashlib
import json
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

ADAPTER = "anthropic"
API_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 32000
"""Messages API 一定要帶 `max_tokens`（含思考內容）；`GenParams` 沒給時用這個。"""

_STOP_REASONS: dict[str, FinishReason] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}
# 串流中途的 `error` 事件：這幾種是伺服器端暫時的問題，可以換金鑰或備援模型重試
_RETRYABLE_STREAM_ERRORS = frozenset(
    {"overloaded_error", "api_error", "rate_limit_error", "timeout_error"}
)


def _tool_input(arguments: str) -> dict[str, Any]:
    """`tool_use.input` 必須是物件；模型給的 JSON 壞掉時（例如被 max_tokens 截斷）送空物件，
    錯誤已經由工具執行器回報在對應的 tool_result 裡。"""
    try:
        value = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _prefix(system: str | None, tools: Any, messages: list[dict[str, Any]]) -> str:
    """請求裡 thinking 區塊之前的內容（system、工具、前面的訊息）的雜湊。

    新模型的 thinking 簽章綁定產生它時的前綴，前綴改過再送回可能 400（例如計畫提示只附在
    當次請求的尾端，下一步就不見了）。送回前比對，不同就不送這則的 thinking（從尾端拿掉是允許的）。
    """
    raw = json.dumps([system, tools, messages], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def _blocks(message: Message) -> list[dict[str, Any]]:
    if message.role == "tool":
        return [
            {"type": "tool_result", "tool_use_id": message.tool_call_id, "content": message.content}
        ]
    # 空字串的 text 區塊會被拒絕；assistant 只呼叫工具時 content 是空的
    blocks: list[dict[str, Any]] = (
        [{"type": "text", "text": message.content}]
        if message.content or message.role != "assistant"
        else []
    )
    blocks.extend(
        {
            "type": "image",
            "source": {"type": "base64", "media_type": image.media_type, "data": image.base64()},
        }
        for image in message.images
    )
    blocks.extend(
        {"type": "tool_use", "id": c.id, "name": c.name, "input": _tool_input(c.arguments)}
        for c in message.tool_calls
    )
    # `reasoning` 只是摘要文字，不送回；thinking 區塊（含簽章）在 provider_meta，見 build_payload
    return blocks


def _tools(request: ChatRequest) -> list[dict[str, Any]] | None:
    return [
        {"name": t.name, "description": t.description, "input_schema": dict(t.parameters)}
        for t in request.tools
    ] or None


def build_payload(request: ChatRequest) -> dict[str, Any]:
    system: list[str] = []
    messages: list[dict[str, Any]] = []
    tools = _tools(request)
    for m in request.messages:
        if m.role == "system" and not messages:
            system.append(m.content)
            continue
        # 對話中途的 system（例如計畫提示）不是每個模型都支援，當成 user 的文字區塊
        role = "assistant" if m.role == "assistant" else "user"
        meta = m.provider_meta
        if (
            meta is not None
            and meta.adapter == ADAPTER
            and meta.data["prefix"] == _prefix("\n\n".join(system) or None, tools, messages)
        ):
            # 同一回合上一步的回應原樣送回（含 thinking 區塊與簽章，工具迴圈內不刪）
            blocks = list(meta.data["content"])
        elif m.role == "system":
            blocks = [{"type": "text", "text": m.content}]
        else:
            blocks = _blocks(m)
        if not blocks:
            continue
        # 連續同角色合併：同一輪的多個 tool_result 必須在同一則 user 訊息裡
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": blocks})

    params = request.params
    payload: dict[str, Any] = {
        "model": request.model,
        "max_tokens": params.max_tokens or DEFAULT_MAX_TOKENS,
        "messages": messages,
        "stream": True,
        # 自動快取到最後一個區塊：工具迴圈的下一步可以命中 system、工具清單和前面的歷史
        "cache_control": {"type": "ephemeral"},
    }
    if system:
        payload["system"] = "\n\n".join(system)
    if tools:
        payload["tools"] = tools
        choice = request.tool_choice
        if choice in ("auto", "none"):
            payload["tool_choice"] = {"type": choice}
        elif choice == "required":
            payload["tool_choice"] = {"type": "any"}
        else:
            payload["tool_choice"] = {"type": "tool", "name": choice}
    if params.temperature is not None:
        payload["temperature"] = params.temperature
    if params.reasoning_effort == "none":
        payload["thinking"] = {"type": "disabled"}
    elif params.reasoning_effort is not None:
        # 新模型預設不回思考文字（display: omitted），要 summarized 才拿得到內容
        payload["thinking"] = {"type": "adaptive", "display": "summarized"}
        payload["output_config"] = {"effort": params.reasoning_effort}
    return payload


def _usage(data: dict[str, Any]) -> Usage:
    """Anthropic 的 `input_tokens` 不含快取讀寫，統一格式的 `input_tokens` 要含。"""
    cache_read = data.get("cache_read_input_tokens") or 0
    cache_write = data.get("cache_creation_input_tokens") or 0
    details = data.get("output_tokens_details") or {}
    return Usage(
        input_tokens=(data.get("input_tokens") or 0) + cache_read + cache_write,
        output_tokens=data.get("output_tokens") or 0,
        cached_tokens=cache_read,
        reasoning_tokens=details.get("thinking_tokens") or 0,
    )


_THINKING = frozenset({"thinking", "redacted_thinking"})


class StreamParser:
    """把 SSE 事件轉成 `ChatChunk`。一次串流一個實例：要記住哪個內容區塊是第幾個工具呼叫。

    同時依序組回完整的回應內容：有 thinking 區塊時，在 `message_delta` 用 `provider_meta`
    帶出去（連同請求前綴的雜湊 `prefix`），下一步原樣送回。
    """

    __slots__ = ("_args", "_content", "_no_args", "_prefix", "_tools", "_usage")

    def __init__(self, prefix: str = "") -> None:
        self._prefix = prefix
        self._usage: dict[str, Any] = {}
        self._tools: dict[int, int] = {}
        """內容區塊 index → 工具呼叫的序號（從 0 起算，和 openai_chat 一樣）。"""
        self._no_args: set[int] = set()
        self._content: dict[int, dict[str, Any]] = {}
        """內容區塊 index → 組到目前為止的區塊（text、thinking、redacted_thinking、tool_use）。"""
        self._args: dict[int, str] = {}

    def feed(self, event: dict[str, Any]) -> list[ChatChunk]:
        match event.get("type"):
            case "message_start":
                self._usage = dict(event["message"].get("usage") or {})
            case "content_block_start":
                block = event["content_block"]
                self._start(event["index"], block)
                if block["type"] == "tool_use":
                    index = len(self._tools)
                    self._tools[event["index"]] = index
                    self._no_args.add(index)
                    delta = ToolCallDelta(index, id=block["id"], name=block["name"])
                    return [ChatChunk(tool_call_delta=delta)]
            case "content_block_delta":
                return self._delta(event["index"], event["delta"])
            case "content_block_stop":
                stopped = self._tools.get(event["index"])
                if stopped is not None and stopped in self._no_args:
                    # 沒有參數的工具可能一個 input_json_delta 都沒有
                    self._no_args.discard(stopped)
                    return [ChatChunk(tool_call_delta=ToolCallDelta(stopped, arguments_delta="{}"))]
            case "message_delta":
                # message_delta 的用量是累計值，以它為準；輸入的部分只在 message_start
                self._usage.update(event.get("usage") or {})
                chunks = []
                if any(b["type"] in _THINKING for b in self._content.values()):
                    chunks.append(ChatChunk(provider_meta=self._meta()))
                reason = _STOP_REASONS.get((event.get("delta") or {}).get("stop_reason") or "")
                if reason is not None:
                    chunks.append(ChatChunk(finish_reason=reason))
                chunks.append(ChatChunk(usage=_usage(self._usage)))
                return chunks
            case "error":
                kind = str((event.get("error") or {}).get("type") or "")[:64]
                raise ProviderError(
                    f"供應商中止回應（{kind}）", retryable=kind in _RETRYABLE_STREAM_ERRORS
                )
        return []  # ping、message_stop、text / thinking 區塊的開始

    def _start(self, index: int, block: dict[str, Any]) -> None:
        match block["type"]:
            case "text":
                self._content[index] = {"type": "text", "text": ""}
            case "thinking":
                self._content[index] = {"type": "thinking", "thinking": "", "signature": ""}
            case "redacted_thinking":
                self._content[index] = dict(block)  # 密文在 `data`，一次給完
            case "tool_use":
                self._content[index] = {
                    "type": "tool_use",
                    "id": block["id"],
                    "name": block["name"],
                }
                self._args[index] = ""

    def _meta(self) -> ProviderMeta:
        content = []
        for index, block in self._content.items():
            if block["type"] == "tool_use":
                block = block | {"input": _tool_input(self._args[index])}
            elif block["type"] == "text" and not block["text"]:
                continue  # 空的 text 區塊送回會被拒絕
            content.append(block)
        return ProviderMeta(ADAPTER, {"content": content, "prefix": self._prefix})

    def _delta(self, block_index: int, delta: dict[str, Any]) -> list[ChatChunk]:
        block = self._content.get(block_index)
        if block is not None:
            match delta.get("type"):
                case "text_delta":
                    block["text"] += delta.get("text") or ""
                case "thinking_delta":
                    block["thinking"] += delta.get("thinking") or ""
                case "signature_delta":
                    block["signature"] += delta.get("signature") or ""
                case "input_json_delta":
                    self._args[block_index] += delta.get("partial_json") or ""
        match delta.get("type"):
            case "text_delta" if delta.get("text"):
                return [ChatChunk(text_delta=delta["text"])]
            case "thinking_delta" if delta.get("thinking"):
                return [ChatChunk(reasoning_delta=delta["thinking"])]
            case "input_json_delta" if delta.get("partial_json"):
                index = self._tools[block_index]
                self._no_args.discard(index)
                return [
                    ChatChunk(
                        tool_call_delta=ToolCallDelta(index, arguments_delta=delta["partial_json"])
                    )
                ]
        return []  # signature_delta 等（已記在 `_content`）


async def _error_code(resp: aiohttp.ClientResponse) -> str:
    try:
        body = await resp.json(content_type=None)
    except (ValueError, aiohttp.ClientError):
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    return str(error.get("type") or "")[:64] if isinstance(error, dict) else ""


class AnthropicProvider:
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
        self._url = base_url.rstrip("/") + "/v1/messages"
        self._api_key = api_key
        self._read_timeout_s = read_timeout_s

    def __repr__(self) -> str:
        return f"AnthropicProvider(url={self._url!r})"

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": API_VERSION,
            "Accept": "text/event-stream",
        }
        # 思考可能很久才吐第一個字，所以只限制「兩次收到資料的間隔」，不限總時間。
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=self._read_timeout_s)
        payload = build_payload(request)
        parser = StreamParser(
            _prefix(payload.get("system"), payload.get("tools"), payload["messages"])
        )
        try:
            async with self._session.post(
                self._url, json=payload, headers=headers, timeout=timeout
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
                        continue  # `event:` 行、空行；事件種類也在 data 的 type 裡
                    for chunk in parser.feed(sse_json(line)):
                        yield chunk
        except TimeoutError as exc:
            raise ProviderError("供應商回應逾時", retryable=True) from exc
        except aiohttp.ClientError as exc:
            raise ProviderError(
                f"無法連線到供應商（{type(exc).__name__}）", retryable=True
            ) from exc
