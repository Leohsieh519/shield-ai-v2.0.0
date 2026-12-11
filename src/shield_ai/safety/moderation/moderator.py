"""依序試審查模型鏈，全部失敗時 fail-closed（02 §4.3、§4.5）。"""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import structlog

from shield_ai.safety.moderation.base import (
    ImageModerationProvider,
    ModerationProvider,
    ModerationUnavailable,
)
from shield_ai.safety.moderation.categories import Action, Category, decide

log = structlog.get_logger(__name__)

THRESHOLD = 0.5
"""分數達到這個值才算命中這個分類。"""


@dataclass(frozen=True, slots=True)
class Verdict:
    action: Action
    categories: frozenset[Category]
    provider: str


Providers = Sequence[ModerationProvider] | Callable[[], Sequence[ModerationProvider]]
"""固定的審查模型鏈，或每次審查時取目前的鏈（`/admin` 改了 `moderation` 角色不用重啟，#90）。"""

ImageProviders = Sequence[ImageModerationProvider] | Callable[[], Sequence[ImageModerationProvider]]
"""`moderation_image` 角色的鏈，寫法同 `Providers`；可以是空的（審查圖片時 fail-closed）。"""

IMAGE_NOT_CONFIGURED = "沒有設定圖片審查模型"
IMAGE_UNAVAILABLE = "圖片審查暫時無法使用"
IMAGE_BLOCKED = "圖片未通過內容審查"


@dataclass(frozen=True, slots=True)
class ImageCheck:
    """圖片審查的結果。`allowed` 是 False 時圖片不交給模型，`reason` 給使用者看（02 §4.3）。"""

    verdict: Verdict | None
    """None：沒有審查（沒有設定 `moderation_image` 角色，或鏈全部失敗）。"""
    reason: str | None = None

    @property
    def allowed(self) -> bool:
        return self.verdict is not None and self.verdict.action is not Action.BLOCK


class Moderator:
    def __init__(self, providers: Providers, image_providers: ImageProviders = ()) -> None:
        if callable(image_providers):
            self._image_providers = image_providers
        else:
            image_chain = tuple(image_providers)
            self._image_providers = lambda: image_chain
        if callable(providers):
            self._providers = providers
            return
        if not providers:
            raise ValueError("至少要有一個審查模型")
        chain = tuple(providers)
        self._providers = lambda: chain

    async def check(self, text: str, *, response: str | None = None) -> Verdict:
        """主要模型失敗就換備援；全部失敗時丟 `ModerationUnavailable`，呼叫端要拒絕處理。

        有 `response` 時審查的是 bot 的回答（`text` 是它的提問）。
        日誌只記分類、模型、延遲，不記原文。鏈是空的（`/admin` 停用了全部審查模型）也算無法使用。
        """
        for provider in self._providers():
            started = time.monotonic()
            try:
                scores = await provider.classify(text, response=response)
            except ModerationUnavailable as exc:
                log.warning("moderation_provider_failed", provider=provider.name, error=str(exc))
                continue
            categories = frozenset(s.category for s in scores if s.score >= THRESHOLD)
            verdict = Verdict(decide(categories), categories, provider.name)
            log.info(
                "moderation_checked",
                provider=provider.name,
                target="input" if response is None else "response",
                action=verdict.action.value,
                categories=sorted(c.value for c in categories),
                latency_ms=round((time.monotonic() - started) * 1000),
            )
            return verdict
        raise ModerationUnavailable("所有審查模型都無法使用")

    async def check_image(self, media_type: str, data: bytes) -> ImageCheck:
        """用 `moderation_image` 角色的鏈審查一張圖片，主要模型失敗就換備援（#127）。

        fail-closed：鏈是空的、或全部失敗時回傳不能交給模型的結果，不丟例外。
        日誌只記格式、大小、分類、模型、延遲，不記圖片內容。
        """
        chain = self._image_providers()
        if not chain:
            log.warning("image_moderation_not_configured", media_type=media_type)
            return ImageCheck(None, IMAGE_NOT_CONFIGURED)
        for provider in chain:
            started = time.monotonic()
            try:
                scores = await provider.classify_image(media_type, data)
            except ModerationUnavailable as exc:
                log.warning("moderation_provider_failed", provider=provider.name, error=str(exc))
                continue
            categories = frozenset(s.category for s in scores if s.score >= THRESHOLD)
            verdict = Verdict(decide(categories), categories, provider.name)
            log.info(
                "moderation_checked",
                provider=provider.name,
                target="image",
                media_type=media_type,
                size=len(data),
                action=verdict.action.value,
                categories=sorted(c.value for c in categories),
                latency_ms=round((time.monotonic() - started) * 1000),
            )
            reason = IMAGE_BLOCKED if verdict.action is Action.BLOCK else None
            return ImageCheck(verdict, reason)
        return ImageCheck(None, IMAGE_UNAVAILABLE)
