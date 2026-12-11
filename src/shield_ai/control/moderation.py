"""審查事件的記錄（02 §4.4、#138）：`ViolationLog` 的實作。

- `block`：狀態 `pending`（進審查佇列），存加密的原文片段。
- `warn`：狀態 `logged`，只存中繼資料與雜湊（粗話這類量大，進佇列會淹掉真正要處理的事件）。
- `content_hash` 用 HMAC-SHA256：純 SHA-256 的短句可以用字典比對猜出原文。
- 原文片段 30 天後清空；事件本身永久保留。

分級規則與自動冷卻是 #138 的下一個 PR。
"""

import hashlib
import hmac
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.violations import ModerationEvent, Penalty
from shield_ai.storage.moderation import ModerationRepo, NewModerationEvent

EXCERPT_CHARS = 1000
PROMPT_TAIL_CHARS = 300
"""回答被擋時另外存提問的最後幾個字：只看回答判斷不了是不是使用者故意誘導。"""
EXCERPT_DAYS = 30
"""原文片段保留天數（和對話保留 30 天一致，09 §4）。"""


def hash_key(master_key: bytes) -> bytes:
    """從 `MASTER_KEY` 衍生雜湊用的金鑰，不和加密共用同一把。"""
    hkdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"moderation_hash")
    return hkdf.derive(master_key)


def excerpt(event: ModerationEvent) -> str | None:
    if event.verdict.action is not Action.BLOCK:
        return None
    body = event.content[:EXCERPT_CHARS]
    if event.prompt is None:
        return body
    return f"【提問】\n{event.prompt[-PROMPT_TAIL_CHARS:]}\n\n【回答】\n{body}"


class ViolationRecorder:
    def __init__(
        self,
        repo: ModerationRepo,
        *,
        hash_key: bytes,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._hash_key = hash_key
        self._clock = clock

    async def record(self, event: ModerationEvent) -> Penalty | None:
        verdict = event.verdict
        digest = hmac.new(self._hash_key, event.content.encode("utf-8"), hashlib.sha256)
        await self._repo.add(
            NewModerationEvent(
                user_id=event.user_id,
                guild_id=event.guild_id,
                channel_id=event.channel_id,
                session_id=event.session_id,
                target=event.target,
                verdict=verdict.action.value,
                categories=sorted(c.value for c in verdict.categories),
                provider=verdict.provider,
                content_hash=digest.hexdigest(),
                excerpt=excerpt(event),
                status="pending" if verdict.action is Action.BLOCK else "logged",
                created_at=self._clock(),
            )
        )
        return None

    async def clean_up(self) -> int:
        """每日清理：清空超過保留天數的原文片段，回傳清了幾筆。"""
        return await self._repo.clear_excerpts(before=self._clock() - timedelta(days=EXCERPT_DAYS))
