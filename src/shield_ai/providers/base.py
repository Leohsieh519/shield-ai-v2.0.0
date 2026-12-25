"""統一的聊天請求 / 串流格式與 `ChatProvider`（docs/05-model-management.md §1.2）。

生圖模型用另一個介面 `ImageProvider`（#125）。

每個協定適配器（openai_chat、anthropic…）都把各家 API 轉成這裡的型別；Agent 主迴圈只認得這套格式。
"""

import base64
import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol


@dataclass(frozen=True, slots=True)
class ProviderMeta:
    """供應商要求原樣送回的不透明資料（思考簽章、加密推理…，#149）。

    只有 `adapter` 名稱相同的適配器會讀寫 `data`，其他層原樣傳遞、不解讀。只在同一回合的
    工具迴圈內使用，不存進對話記憶。`data` 可能含加密的推理內容，所以 repr 不印出來（不進日誌）。
    """

    adapter: str
    data: Mapping[str, Any] = field(repr=False)


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str
    """模型產生的原始 JSON 字串；解析與驗證由工具執行器負責。"""
    provider_meta: ProviderMeta | None = None
    """工具呼叫層級的不透明資料（例如 Gemini 的 `thoughtSignature`）。"""


@dataclass(frozen=True, slots=True)
class ImagePart:
    """訊息附帶的圖片（#127）。只在這一回合的記憶體裡，不存 DB、不進對話記憶。"""

    media_type: str
    """`image/png`、`image/jpeg`、`image/webp`、`image/gif`。"""
    data: bytes = field(repr=False)
    """原始位元組；repr 不印出來（不進日誌）。"""

    def base64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")

    def data_uri(self) -> str:
        return f"data:{self.media_type};base64,{self.base64()}"


@dataclass(frozen=True, slots=True)
class Message:
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    """只有 `assistant` 會有。"""
    tool_call_id: str | None = None
    """只有 `tool` 會有：回應的是哪個 tool call。"""
    reasoning: str | None = None
    """`assistant` 的思考內容。DeepSeek 在帶工具的請求中要求原樣送回（05 §7），其他供應商可忽略。"""
    provider_meta: ProviderMeta | None = None
    """`assistant` 訊息層級的不透明資料（例如 Anthropic 的 thinking 區塊）。"""
    images: tuple[ImagePart, ...] = ()
    """只有 `user` 會有：交給有 vision 能力的模型看的圖片（#127）。"""


@dataclass(frozen=True, slots=True)
class ToolSchema:
    name: str
    description: str
    parameters: Mapping[str, Any]
    """JSON Schema（由工具參數的 Pydantic model 產生）。"""


Effort = Literal["none", "low", "medium", "high"]
"""思考強度；上限 high（#115）。"""


@dataclass(frozen=True, slots=True)
class GenParams:
    temperature: float | None = None
    max_tokens: int | None = None
    reasoning_effort: Effort | None = None
    """`None` 不送，交給模型預設；`none` 是關閉思考。Router 依模型能力 `reasoning` 調整（#115）。"""


@dataclass(frozen=True, slots=True)
class ChatRequest:
    model: str
    """供應商端的模型 ID（DB `models.model_id`），不是別名。"""
    messages: tuple[Message, ...]
    tools: tuple[ToolSchema, ...] = ()
    tool_choice: Literal["auto", "none", "required"] | str = "auto"
    """`str` 表示強制呼叫這個名稱的工具。"""
    params: GenParams = field(default_factory=GenParams)


@dataclass(frozen=True, slots=True)
class ToolCallDelta:
    """tool call 的串流片段；同一個 `index` 的片段依序串起來就是完整的 call。"""

    index: int
    id: str | None = None
    name: str | None = None
    arguments_delta: str = ""
    provider_meta: ProviderMeta | None = None
    """這個 call 的 `ToolCall.provider_meta`；同一個 `index` 有多個時以最後一個為準。"""


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0
    """`input_tokens` 中命中快取的部分。"""
    reasoning_tokens: int = 0
    """`output_tokens` 中屬於思考內容的部分。"""


FinishReason = Literal["stop", "length", "tool_calls", "content_filter"]


@dataclass(frozen=True, slots=True)
class ChatChunk:
    """串流單位。一個 chunk 可以同時帶多個欄位，沒有的欄位是 `None`。"""

    text_delta: str | None = None
    reasoning_delta: str | None = None
    """思考內容：預設不顯示給使用者，只計 token。"""
    tool_call_delta: ToolCallDelta | None = None
    usage: Usage | None = None
    finish_reason: FinishReason | None = None
    provider_meta: ProviderMeta | None = None
    """這則 assistant 訊息的 `Message.provider_meta`；有多個時以最後一個為準。"""
    queued: int | None = None
    """還沒送出、正在排隊：排第幾位，0 是輪到了（#617）。這種 chunk 沒有其他內容，不算開始回答。"""


class ProviderError(Exception):
    """呼叫供應商失敗。所有適配器共用；訊息只含狀態碼與錯誤代碼，不含金鑰或請求內容。"""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        """429 / 5xx / 逾時 / 連線失敗可以換金鑰或備援模型重試；400 / 401 等不行（05 §5）。"""


def sse_json(data: str) -> Any:
    """SSE `data:` 後面的 JSON。不是合法 JSON（例如連線中途被截斷）時丟可重試的 `ProviderError`，
    讓 Router 換金鑰或備援模型，不讓 `ValueError` 直接往外丟（#151）。所有適配器共用。
    """
    try:
        return json.loads(data.removeprefix("data:"))
    except ValueError:
        raise ProviderError("供應商回應格式錯誤（不是合法的 JSON）", retryable=True) from None


class NoModelAvailable(ProviderError):
    """目錄裡沒有能用的模型（`default` 角色是空的或都停用了），不是供應商暫時出錯（#104）。"""

    def __init__(self) -> None:
        super().__init__("目前沒有可用的模型", retryable=False)


class ChatProvider(Protocol):
    def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        """送出請求並串流回應。失敗時丟 `ProviderError`。

        實作用 `async def` + `yield` 即可符合這個簽名。
        """
        ...


class ImageProvider(Protocol):
    """生圖模型（`kind=image`、角色 `image`，#125）：一個實例對應一個模型。"""

    async def generate(self, prompt: str, *, image: str | None = None) -> str:
        """依提示詞生圖，回傳供應商的圖片網址（直接交給 Discord 顯示，不在本機落地，09 §2）。

        `image` 是要修改的原圖（`data:` URI）；有值時是修圖。失敗時丟 `ProviderError`。
        """
        ...
