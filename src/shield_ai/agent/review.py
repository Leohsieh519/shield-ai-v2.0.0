"""回合裡的內容審查：使用者輸入、模型寫的文字與檔案（02 §4，#84、#127）。

審查事件與自動冷卻也在這裡寫；要不要結束回合由 `AgentLoop` 決定。
"""

import hashlib
from collections.abc import Callable, Sequence

import structlog

from shield_ai.agent.events import FileProduced, TurnFailed
from shield_ai.agent.inbound import InboundMessage
from shield_ai.inputs.files import LISTING
from shield_ai.memory.session import place_id
from shield_ai.providers.base import ImagePart
from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.moderator import Moderator, Verdict
from shield_ai.safety.moderation.violations import (
    ModerationEvent,
    Penalty,
    ViolationLog,
    cleared,
    penalty_reply,
    report,
)

log = structlog.get_logger(__name__)


class Review:
    def __init__(
        self,
        moderator: Moderator | None,
        violations: ViolationLog | None,
        blocked_images: Callable[[str], Sequence[tuple[ImagePart, Verdict]]] | None,
    ) -> None:
        self._moderator = moderator
        self._violations = violations
        self._blocked_images = blocked_images

    async def check(
        self,
        inbound: InboundMessage,
        session_id: str,
        text: str,
        *,
        response: str | None = None,
        unavailable: str = "內容審查暫時無法使用，請稍後再試",
    ) -> TurnFailed | None:
        """擋下時回傳要回覆的訊息（不重複原文）；審查無法使用時拒絕處理（fail-closed，02 §4.3）。

        有 `response` 時審查的是 bot 的回答，`text` 是它的提問。
        擋下與警告都寫入審查事件；寫入失敗不影響擋不擋（`report` 只記 error log）。
        這一則觸發自動冷卻時，回覆改成告知暫停到什麼時候（#138）。
        """
        if self._moderator is None:
            return None
        try:
            verdict = await self._moderator.check(text, response=response)
        except ModerationUnavailable:
            log.error("moderation_unavailable")
            return TurnFailed(unavailable, retryable=True)
        if (
            verdict.action is Action.BLOCK
            and response is None
            and await cleared(self._violations, inbound.user.id, text)
        ):
            return None  # 人工標成誤判的同一段輸入（#598）
        penalty = None
        if verdict.action is not Action.ALLOW:
            event = ModerationEvent(
                user_id=inbound.user.id,
                guild_id=inbound.scope.guild_id,
                channel_id=place_id(inbound.scope),
                session_id=session_id,
                target="input" if response is None else "response",
                verdict=verdict,
                content=text if response is None else response,
                prompt=None if response is None else text,
            )
            penalty = await report(self._violations, event)
        if verdict.action is Action.BLOCK:
            # 日誌只記使用者與分類；片段加密存在 moderation_events
            log.warning(
                "moderation_blocked",
                user_id=inbound.user.id,
                target="input" if response is None else "response",
                categories=sorted(c.value for c in verdict.categories),
            )
            if response is not None:
                return TurnFailed("⚠️ 這個回答不符合使用規範，已經移除。")
            if penalty is not None:
                return TurnFailed(penalty_reply(penalty))
            return TurnFailed("⚠️ 這則內容不符合使用規範，所以沒辦法處理。")
        return None

    async def images(self, inbound: InboundMessage, session_id: str) -> Penalty | None:
        """被擋下的圖片寫入審查事件（#127）；圖片本身已經不交給模型。
        `content` 是圖片的 SHA-256。觸發自動冷卻時回傳 `Penalty`，這回合改成告知暫停。"""
        said = inbound.text.partition(LISTING)[0].strip()
        penalty = None
        for image, verdict in self._blocked_images(session_id) if self._blocked_images else ():
            event = ModerationEvent(
                user_id=inbound.user.id,
                guild_id=inbound.scope.guild_id,
                channel_id=place_id(inbound.scope),
                session_id=session_id,
                target="image",
                verdict=verdict,
                content=hashlib.sha256(image.data).hexdigest(),
                prompt=said or None,
                image=(image.media_type, image.data),
            )
            penalty = await report(self._violations, event) or penalty
        return penalty

    async def files(
        self, inbound: InboundMessage, session_id: str, files: list[FileProduced]
    ) -> TurnFailed | None:
        """檔案內容是模型寫的、會附在回答上：和回答一樣要審查（#84）。

        不是文字、又沒有附上原文的檔案沒辦法審查，`decode` 會丟出例外，不會送出（#698）。
        """
        content = "\n".join(
            f.data.decode() if f.source is None else f.source for f in files if f.data is not None
        )
        if not content.strip():
            return None
        return await self.check(inbound, session_id, inbound.text, response=content)
