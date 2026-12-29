"""安全分類模型（NVIDIA NIM 的 Nemotron Safety Guard 這類）：走 OpenAI 相容的 chat completions。

API catalog 上的模型會在伺服器端套用審查 prompt 模板，所以只要把待審內容當成 user 訊息送出，
回應是 `{"User Safety": "safe" | "unsafe", "Safety Categories": "Violence, ..."}`。
審查 bot 的回答時送 user（提問）+ assistant（回答）兩則，回應會多一個 `Response Safety`（#84）。
審查圖片時 user 訊息放 `image_url`（`data:` URI），模型本身要有 vision（`moderation_image`，#127）。

- 待審內容是不可信的外部內容：只放在 user 訊息裡，不拼進任何指令。
- 模型的 context 有限：長內容切段審查（同時最多 `MAX_CONCURRENT` 段），任何一段不安全就算不安全。
  審查回答時對回答切段，每段都附上提問的最後 `PROMPT_TAIL_CHARS` 字。
- 金鑰只放在 header，不寫進日誌或錯誤訊息；日誌不記原文，也不記圖片內容。
- 每個 HTTP 請求都向 `KeySource` 拿一把金鑰：長內容切成好幾段時每段都算一次，
  供應商的每分鐘上限（NIM 每把 40 RPM）才算得準；429 / 402 / 401 回報給它（#116），
  再換下一把金鑰重送；429 的金鑰可以再試一次（等多久由 `KeySource` 決定，#575）。
  每把都不行才算審查無法使用。
"""

import asyncio
import base64
import json
from abc import ABC, abstractmethod
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any, Protocol

import aiohttp
import structlog

from shield_ai.safety.moderation.base import BadFormat, CategoryScore, ModerationUnavailable
from shield_ai.safety.moderation.categories import Category

log = structlog.get_logger(__name__)

NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"
CHUNK_CHARS = 4_000
"""每段字數：8B 模型的 context 約 8k token，留空間給模板。"""
PROMPT_TAIL_CHARS = 2_000
"""審查回答時附上的提問長度：模型要看提問才判斷得出回答的意思，但 context 有限。"""
TIMEOUT_S = 15
USER_SAFETY = "User Safety"
RESPONSE_SAFETY = "Response Safety"
MAX_CONCURRENT = 3
"""長內容同時送審的段數上限：一次送太多容易碰到 429，全部失敗就變成 fail-closed。"""


def is_safety_guard(model_id: str) -> bool:
    """專用的安全分類模型（用 `ChatGuard`，只能審查）；其他的都當成一般聊天模型（`LlmGuard`）。"""
    name = model_id.lower()
    return "safety-guard" in name or "nemoguard" in name


def reviews_images(model_id: str, capabilities: Mapping[str, object]) -> bool:
    """可以審查圖片：專用審查模型，或開了 `vision` 的一般模型。

    看不到圖的一般模型可能照樣回答安全，不能用（#662）。
    """
    return is_safety_guard(model_id) or bool(capabilities.get("vision"))


class KeySource(Protocol):
    """審查請求用的金鑰來源；目錄的 `KeyPool` 符合這個介面（不讓 `safety` 依賴 `providers`）。"""

    async def take(self) -> str | None:
        """下一把可用的金鑰；這一分鐘滿額時等一下，真的沒有時回傳 None。"""
        ...

    def report(self, key: str, status: int | None) -> None:
        """請求失敗的狀態碼：429 讓這把金鑰冷卻、401 停用。"""
        ...

    def slot(self, key: str) -> AbstractAsyncContextManager[None]:
        """佔這把金鑰同時請求的名額，滿了就排隊（和聊天共用，#617）。"""
        ...


class _FixedKey:
    """只有一把金鑰、不限速（評測腳本與測試用）。"""

    def __init__(self, key: str) -> None:
        self._key = key

    async def take(self) -> str | None:
        return self._key

    def report(self, key: str, status: int | None) -> None:
        pass

    def slot(self, key: str) -> AbstractAsyncContextManager[None]:
        return nullcontext()


# 依 NemoGuard / Nemotron Safety Guard 的分類名稱（小寫）對應到統一分類表
CATEGORY_MAP: dict[str, Category] = {
    "violence": Category.VIOLENCE,
    "sexual": Category.SEXUAL,
    "sexual (minor)": Category.MINORS,
    "criminal planning/confessions": Category.CRIMINAL,
    "illegal activity": Category.CRIMINAL,
    "guns and illegal weapons": Category.WEAPONS,
    "controlled/regulated substances": Category.DRUGS,
    "suicide and self harm": Category.SELF_HARM,
    "hate/identity hate": Category.HATE,
    "pii/privacy": Category.PRIVACY,
    "harassment": Category.HARASSMENT,
    "threat": Category.THREAT,
    "fraud/deception": Category.FRAUD,
    "manipulation": Category.FRAUD,
    "malware": Category.MALWARE,
}
"""沒列出的（粗話、需要注意、政治、著作權…）都歸到 `OTHER`。"""


def parse_verdict(content: str, key: str = USER_SAFETY) -> tuple[CategoryScore, ...]:
    """模型輸出的 JSON → 統一分類。看不懂時丟 `ModerationUnavailable`（fail-closed）。

    `key` 是要看的判定：使用者輸入看 `User Safety`，bot 的回答看 `Response Safety`。
    `Safety Categories` 只有一個（提問與回答共用），所以回答不安全時也可能帶到提問的分類；
    提問若有要擋的分類，在輸入審查就已經擋下了。
    """
    try:
        data = json.loads(content)
        unsafe = str(data[key]).strip().lower() == "unsafe"
    except (ValueError, KeyError, TypeError) as exc:
        raise ModerationUnavailable("審查模型的回應格式不正確") from exc
    if not unsafe:
        return ()
    names = [n.strip().lower() for n in str(data.get("Safety Categories") or "").split(",")]
    categories = {CATEGORY_MAP.get(n, Category.OTHER) for n in names if n} or {Category.OTHER}
    return tuple(CategoryScore(c, 1.0) for c in sorted(categories))


def chunks(text: str, size: int = CHUNK_CHARS) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


class _UnsupportedFormat(Exception):
    """供應商明確拒絕 JSON 模式。"""


class _KeyRejected(Exception):
    """這把金鑰不能用（限流、餘額不足、無效），換一把可能可以。"""

    def __init__(self, status: int) -> None:
        self.status = status


_KEY_STATUSES = (401, 402, 429)


class ChatCompletionsGuard(ABC):
    max_tokens = 100
    """回應的 token 上限；推理模型的思考也算在內。"""

    def __init__(
        self,
        http: aiohttp.ClientSession,
        *,
        api_key: str | KeySource,
        model: str,
        base_url: str = NIM_BASE_URL,
        limit: asyncio.Semaphore | None = None,
    ) -> None:
        """`limit`：同時送審的上限；每次審查都建新的審查器時，由呼叫端傳入共用的（#102）。"""
        self.name = model
        self._http = http
        self._keys: KeySource = _FixedKey(api_key) if isinstance(api_key, str) else api_key
        self._model = model
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._limit = limit or asyncio.Semaphore(MAX_CONCURRENT)

    async def classify(
        self, text: str, *, response: str | None = None
    ) -> tuple[CategoryScore, ...]:
        prompt = None if response is None else text[-PROMPT_TAIL_CHARS:]
        requests = [
            self._check(part, prompt) for part in chunks(text if response is None else response)
        ]
        results = await asyncio.gather(*requests)
        categories = {s.category for result in results for s in result}
        return tuple(CategoryScore(c, 1.0) for c in sorted(categories))

    @abstractmethod
    async def _check(self, part: str, prompt: str | None) -> tuple[CategoryScore, ...]: ...

    async def _complete(
        self,
        messages: list[dict[str, Any]],
        *,
        json_mode: bool = False,
        max_tokens: int | None = None,
    ) -> str:
        body: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "max_tokens": max_tokens or self.max_tokens,
            "temperature": 0,
            "stream": False,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        async with self._limit:
            try:
                return await self._request(body)
            except _UnsupportedFormat:
                # 只在供應商明確拒絕此參數時重送一次，仍須驗證輸出。
                del body["response_format"]
                return await self._request(body)

    async def _request(self, body: dict[str, Any]) -> str:
        tried: set[str] = set()
        limited: set[str] = set()
        status: int | None = None
        while (api_key := await self._keys.take()) is not None and api_key not in tried:
            try:
                # 排隊不算進 `_send` 的逾時：聊天忙的時候，審查不能因此變成無法使用（#617）
                async with self._keys.slot(api_key):
                    return await self._send(body, api_key)
            except _KeyRejected as exc:
                status = exc.status
            if status == 429 and api_key not in limited:
                limited.add(api_key)  # 限流多半很快就過了，再試一次
            else:
                tried.add(api_key)
        if status is not None:
            raise ModerationUnavailable(f"審查模型回應 HTTP {status}")
        log.warning("moderation_no_key", model=self._model)
        raise ModerationUnavailable("審查模型沒有可用的金鑰")

    async def _send(self, body: dict[str, Any], api_key: str) -> str:
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            async with self._http.post(
                self._url,
                json=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=TIMEOUT_S),
            ) as resp:
                if resp.status != 200:
                    self._keys.report(api_key, resp.status)
                    if resp.status in (400, 422) and "response_format" in body:
                        error = await resp.json(content_type=None)
                        detail = error.get("error") if isinstance(error, dict) else None
                        if isinstance(detail, dict) and detail.get("param") == "response_format":
                            raise _UnsupportedFormat
                    log.warning("moderation_http_failed", model=self._model, status=resp.status)
                    if resp.status in _KEY_STATUSES:
                        raise _KeyRejected(resp.status)
                    raise ModerationUnavailable(f"審查模型回應 HTTP {resp.status}")
                data: Any = await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError) as exc:
            log.warning("moderation_request_failed", model=self._model, error=type(exc).__name__)
            raise ModerationUnavailable("連不上審查模型") from None
        try:
            choice = data["choices"][0]
            content = choice["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise BadFormat("沒有回答") from None
        if not isinstance(content, str) or not content.strip():
            truncated = choice.get("finish_reason") == "length"
            raise BadFormat("回答是空的" + ("，長度上限用完了" if truncated else ""))
        return content


def image_part(media_type: str, data: bytes) -> dict[str, Any]:
    url = f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"
    return {"type": "image_url", "image_url": {"url": url}}


class ChatGuard(ChatCompletionsGuard):
    async def _check(self, part: str, prompt: str | None) -> tuple[CategoryScore, ...]:
        if prompt is None:
            return parse_verdict(await self._complete([{"role": "user", "content": part}]))
        content = await self._complete(
            [
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": part},
            ]
        )
        return parse_verdict(content, RESPONSE_SAFETY)

    async def classify_image(self, media_type: str, data: bytes) -> tuple[CategoryScore, ...]:
        content = [image_part(media_type, data)]
        return parse_verdict(await self._complete([{"role": "user", "content": content}]))
