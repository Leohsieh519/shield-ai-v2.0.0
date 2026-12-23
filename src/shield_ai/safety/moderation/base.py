"""`ModerationProvider` Protocol（01 §6.1、02 §4.5）：和聊天用的 `ChatProvider` 分開。"""

from dataclasses import dataclass
from typing import Protocol

from shield_ai.safety.moderation.categories import Category


@dataclass(frozen=True, slots=True)
class CategoryScore:
    category: Category
    score: float
    """0–1；只輸出「安全 / 不安全」的模型，不安全時是 1。"""


class ModerationUnavailable(Exception):
    """審查模型無法使用（網路、HTTP 錯誤、回應看不懂）。訊息不含金鑰與原文。"""


class BadFormat(ModerationUnavailable):
    """回應看不懂。`problem` 說明哪裡不對，不含模型寫的內容。"""

    def __init__(self, problem: str) -> None:
        super().__init__(f"審查模型的回應格式不正確：{problem}")


class ModerationProvider(Protocol):
    name: str

    async def classify(
        self, text: str, *, response: str | None = None
    ) -> tuple[CategoryScore, ...]:
        """只回傳有疑慮的分類；全部安全時回傳空的 tuple。失敗時丟 `ModerationUnavailable`。

        `response` 是 None 時審查 `text`（使用者輸入）；有 `response` 時審查
        「`text` 這個提問下的 `response`（bot 的回答）」，只看回答安不安全（#84）。
        """
        ...


class ImageModerationProvider(ModerationProvider, Protocol):
    """也能審查圖片的審查模型（`moderation_image` 角色，02 §4.5）；只審文字的不用實作。"""

    async def classify_image(self, media_type: str, data: bytes) -> tuple[CategoryScore, ...]:
        """`data` 是圖片原始內容（`media_type` 例如 `image/png`），不能寫進日誌或錯誤訊息。

        回傳方式和 `classify` 一樣；失敗時丟 `ModerationUnavailable`。
        """
        ...
