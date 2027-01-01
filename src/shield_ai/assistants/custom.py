"""使用者自己建立的助理（01 §5.11、#724）：檢查、內容審查與儲存。

- 只有名稱、圖示、個性與專長、模型；不能指定工具或權限，所以不會擴權。
- 存之前名稱與個性都經過內容審查；審查無法使用時不存（fail-closed）。
- 第一版只有本人能用，不能分享。
"""

import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime

from shield_ai.memory.profile import MAX_CUSTOM
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.saved_text import screen_saved_text
from shield_ai.safety.moderation.violations import ViolationLog
from shield_ai.storage.assistants import AssistantDraft, AssistantRepo, StoredAssistant

MAX_NAME = 20
MAX_ICON = 10
"""一個表情符號可能由好幾個字元組成（例如 👩🏽‍🏫）。"""
MAX_PERSONA = MAX_CUSTOM
MAX_PER_USER = 10
DEFAULT_ICON = "🤖"

BAD_NAME = f"名稱要是 1～{MAX_NAME} 個字，只能用文字、數字、`-` 和 `_`，不能有空白或其他符號。"
BAD_ICON = "圖示請填一個表情符號，例如 🎓；不能用文字或伺服器的自訂表情符號。"
BAD_PERSONA = f"個性與專長要是 1～{MAX_PERSONA:,} 個字。"
DUPLICATE = "你已經有同名的助理，請換一個名稱。"
FULL = f"每個人最多 {MAX_PER_USER} 個助理，請先刪掉不用的。"
MISSING = "找不到這個助理，可能已經刪除。"
UNAVAILABLE = "內容審查暫時無法使用，所以沒有儲存，請稍後再試。"
BLOCKED = "⚠️ 這個助理的內容不符合使用規範，所以沒有儲存。"


def _is_emoji(icon: str) -> bool:
    """每個字元都是符號，或是用來組合表情符號的字元；文字、標點與空白都不行。

    `Cn` 是這個 Python 還不認得的新表情符號。
    """
    kinds = [unicodedata.category(c) for c in icon if c != "\u200d"]  # ZWJ 用來接兩個符號
    return (
        len(icon) <= MAX_ICON
        and any(k in ("So", "Cn") for k in kinds)
        and all(k in ("So", "Cn", "Sk", "Mn", "Me") for k in kinds)
    )


def _normalize(draft: AssistantDraft) -> AssistantDraft:
    return AssistantDraft(
        unicodedata.normalize("NFKC", draft.name).strip(),
        draft.icon.strip() or DEFAULT_ICON,
        draft.persona.strip(),
        draft.model_id,
    )


def _check(draft: AssistantDraft) -> str | None:
    # 名稱不能有空白：`&問 -a <名稱> <內容>` 用空白分隔
    if not 0 < len(draft.name) <= MAX_NAME or not all(c.isalnum() or c in "-_" for c in draft.name):
        return BAD_NAME
    if not _is_emoji(draft.icon):
        return BAD_ICON
    if not 0 < len(draft.persona) <= MAX_PERSONA:
        return BAD_PERSONA
    return None


class UserAssistants:
    def __init__(
        self,
        repo: AssistantRepo,
        moderator: Moderator | None,
        violations: ViolationLog | None,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """`moderator` 是 None（只限本機開發）時不審查。"""
        self._repo = repo
        self._moderator = moderator
        self._violations = violations
        self._clock = clock

    async def owned(self, user_id: int) -> list[StoredAssistant]:
        return await self._repo.owned(user_id)

    async def save(
        self,
        user_id: int,
        draft: AssistantDraft,
        *,
        guild_id: int | None,
        channel_id: int,
        assistant_id: int | None = None,
    ) -> str | None:
        """新增（`assistant_id` 是 None）或修改自己的助理。

        成功時回傳 None，否則回傳要給使用者看的原因。`guild_id`、`channel_id` 只給審查事件用。
        """
        draft = _normalize(draft)
        if (problem := _check(draft)) is not None:
            return problem
        refusal = await screen_saved_text(
            self._moderator,
            self._violations,
            f"{draft.name}\n\n{draft.persona}",
            user_id=user_id,
            guild_id=guild_id,
            channel_id=channel_id,
            blocked=BLOCKED,
            unavailable=UNAVAILABLE,
        )
        if refusal is not None:
            return refusal
        result = await self._repo.save(
            user_id, assistant_id, draft, limit=MAX_PER_USER, now=self._clock()
        )
        return {"saved": None, "duplicate": DUPLICATE, "full": FULL, "missing": MISSING}[result]

    async def delete(self, user_id: int, assistant_id: int) -> bool:
        return await self._repo.delete(user_id, assistant_id)
