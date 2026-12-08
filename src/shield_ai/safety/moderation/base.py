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
