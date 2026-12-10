"""OpenAI 相容的 `POST /images/generations`（#125）。

請求格式照 v1 的 Agnes（`agnes-image-2.1-flash`，目前唯一驗證過的供應商）：
`response_format` 和修圖的原圖放在最上層的 `extra_body` 欄位（不是 OpenAI 標準），
只要求回傳網址，圖片不經過主機（09 §2）。
"""

from typing import Any

import aiohttp

from shield_ai.providers.adapters.openai_chat import _error_code
from shield_ai.providers.base import ProviderError

SIZE = "1920x1080"
"""生圖的尺寸，和 v1 的預設一樣；修圖不送，沿用原圖。"""


class OpenAIImagesProvider:
    """一個模型、一把金鑰一個實例，共用呼叫端傳入的 `aiohttp.ClientSession`。"""

    __slots__ = ("_api_key", "_model", "_session", "_timeout_s", "_url")

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float = 120,
    ) -> None:
        self._session = session
        self._url = base_url.rstrip("/") + "/images/generations"
        self._api_key = api_key
        self._model = model
        self._timeout_s = timeout_s

    def __repr__(self) -> str:
        return f"{type(self).__name__}(url={self._url!r}, model={self._model!r})"

    async def generate(self, prompt: str, *, image: str | None = None) -> str:
        extra: dict[str, Any] = {"response_format": "url"}
        payload: dict[str, Any] = {"model": self._model, "prompt": prompt, "extra_body": extra}
        if image is None:
            payload["size"] = SIZE
        else:
            extra["image"] = [image]
        headers = {"Authorization": f"Bearer {self._api_key}"}
        timeout = aiohttp.ClientTimeout(total=self._timeout_s, sock_connect=10)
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
                data = await resp.json(content_type=None)
        except TimeoutError as exc:
            raise ProviderError("供應商回應逾時", retryable=True) from exc
        except aiohttp.ClientError as exc:
            raise ProviderError(
                f"無法連線到供應商（{type(exc).__name__}）", retryable=True
            ) from exc
        except ValueError as exc:
            raise ProviderError("供應商回應格式錯誤（不是合法的 JSON）", retryable=True) from exc
        try:
            url = data["data"][0]["url"]
        except (KeyError, IndexError, TypeError):
            url = None
        # 網址會交給 Discord 顯示：只接受 http(s)
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            raise ProviderError("供應商沒有回傳圖片網址", retryable=False)
        return url
