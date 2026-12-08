"""依序試審查模型鏈，全部失敗時 fail-closed（02 §4.3、§4.5）。"""

import time
from collections.abc import Sequence
from dataclasses import dataclass

import structlog

from shield_ai.safety.moderation.base import ModerationProvider, ModerationUnavailable
from shield_ai.safety.moderation.categories import Action, Category, decide

log = structlog.get_logger(__name__)

THRESHOLD = 0.5
"""分數達到這個值才算命中這個分類。"""


@dataclass(frozen=True, slots=True)
class Verdict:
    action: Action
    categories: frozenset[Category]
    provider: str


class Moderator:
    def __init__(self, providers: Sequence[ModerationProvider]) -> None:
        if not providers:
            raise ValueError("至少要有一個審查模型")
        self._providers = tuple(providers)

    async def check(self, text: str, *, response: str | None = None) -> Verdict:
        """主要模型失敗就換備援；全部失敗時丟 `ModerationUnavailable`，呼叫端要拒絕處理。

        有 `response` 時審查的是 bot 的回答（`text` 是它的提問）。
        日誌只記分類、模型、延遲，不記原文。
        """
        for provider in self._providers:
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
