"""依序試審查模型鏈，全部失敗時 fail-closed（02 §4.3、§4.5）；
Developer 開了 fail-open（#132）期間，全部失敗改成放行。"""

import time
from collections.abc import Awaitable, Callable, Sequence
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

FailOpenCheck = Callable[[], Awaitable[bool]]
"""全部審查模型都失敗時問：現在是不是 fail-open（`control.fail_open.ModerationFailOpen.active`）。
讀不到狀態時它自己回 False（fail-closed）。沒有給的話永遠 fail-closed。"""

FAIL_OPEN_PROVIDER = "fail_open"
"""fail-open 放行時 `Verdict.provider` 的值：沒有審查模型判定過。"""

IMAGE_NOT_CONFIGURED = "沒有設定圖片審查模型"
IMAGE_UNAVAILABLE = "圖片審查暫時無法使用"
IMAGE_BLOCKED = "圖片沒有通過內容審查"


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
    def __init__(
        self,
        providers: Providers,
        image_providers: ImageProviders = (),
        fail_open: FailOpenCheck | None = None,
    ) -> None:
        self._fail_open = fail_open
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

    async def _passes(self) -> bool:
        return self._fail_open is not None and await self._fail_open()

    async def check(
        self, text: str, *, response: str | None = None, allow_fail_open: bool = True
    ) -> Verdict:
        """主要模型失敗就換備援；全部失敗時丟 `ModerationUnavailable`，呼叫端要拒絕處理。

        有 `response` 時審查的是 bot 的回答（`text` 是它的提問）。
        日誌只記分類、模型、延遲，不記原文。鏈是空的（`/admin` 停用了全部審查模型）也丟例外。

        開了 fail-open 時，全部失敗改成回傳 `provider` 是 `FAIL_OPEN_PROVIDER` 的放行判定，
        並記一筆日誌（不含原文）；只有「無法使用」會放行，模型判定擋下的照擋。
        鏈是空的是沒有設定、不是服務無法使用，照樣不放行（和 `check_image` 一樣）。
        存下來會一直套用的內容（`/設定` 的自訂指令）傳 `allow_fail_open=False`，不放行。
        """
        chain = self._providers()
        for provider in chain:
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
        if chain and allow_fail_open and await self._passes():
            log.warning(
                "moderation_fail_open_passed",
                target="input" if response is None else "response",
                chars=len(text) if response is None else len(response),
            )
            return Verdict(Action.ALLOW, frozenset(), FAIL_OPEN_PROVIDER)
        raise ModerationUnavailable("所有審查模型都無法使用")

    async def check_image(self, media_type: str, data: bytes) -> ImageCheck:
        """用 `moderation_image` 角色的鏈審查一張圖片，主要模型失敗就換備援（#127）。

        fail-closed：鏈是空的、或全部失敗時回傳不能交給模型的結果，不丟例外。
        日誌只記格式、大小、分類、模型、延遲，不記圖片內容。

        Developer 開了 fail-open 時，**全部失敗**（`IMAGE_UNAVAILABLE`）改成放行；
        沒有設定圖片審查模型（鏈是空的）是沒設定、不是服務無法使用，照樣不放行。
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
        if await self._passes():
            log.warning(
                "moderation_fail_open_passed",
                target="image",
                media_type=media_type,
                size=len(data),
            )
            return ImageCheck(Verdict(Action.ALLOW, frozenset(), FAIL_OPEN_PROVIDER))
        return ImageCheck(None, IMAGE_UNAVAILABLE)
