"""使用者自己建立的助理（01 §5.11、#724）：檢查、內容審查、儲存，與決定這次用哪一個。

- 只有名稱、圖示、個性與專長、模型；不能指定工具或權限，所以不會擴權。
- 存之前名稱與個性都經過內容審查；審查無法使用時不存（fail-closed）。
- 第一版只有本人能用，不能分享。
"""

import unicodedata
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime

import structlog

from shield_ai.agent.inbound import InboundMessage, Persona, Scope
from shield_ai.assistants.builtin import BUILTIN, BuiltinAssistant
from shield_ai.control.flags import Flags
from shield_ai.memory.profile import MAX_CUSTOM
from shield_ai.memory.session import place_id
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.saved_text import screen_saved_text
from shield_ai.safety.moderation.violations import ViolationLog
from shield_ai.storage.assistants import AssistantDraft, AssistantRepo, StoredAssistant

log = structlog.get_logger(__name__)

AnyAssistant = StoredAssistant | BuiltinAssistant

PLAIN = "一般的輝盾 AI"
"""沒有選助理時顯示的名稱。"""

ASSISTANTS_FLAG = "assistants"
"""關掉時照一般的 bot 回答；已經建立的助理留著。"""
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
CLOSED = "自訂助理目前沒有開放，不指定助理就可以照常提問。"
NOT_FOUND = "找不到這個助理。"
PICK_FAILED = "服務暫時無法使用，請稍後再試。"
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


def _name(name: str) -> str:
    return unicodedata.normalize("NFKC", name).strip()


def _normalize(draft: AssistantDraft) -> AssistantDraft:
    return AssistantDraft(
        _name(draft.name),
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
        flags: Flags | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """`moderator` 是 None（只限本機開發）時不審查；`flags` 是 None 時當成開著（測試用）。"""
        self._flags = flags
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

    async def enabled(self, user_id: int, scope: Scope) -> bool:
        return self._flags is None or await self._flags.enabled(
            ASSISTANTS_FLAG,
            guild_id=scope.guild_id,
            channel_id=scope.channel_id,
            user_id=user_id,
        )

    async def available(self, user_id: int) -> list[AnyAssistant]:
        """自己的加上內建的。自己有同名的時候用自己的，所以複製一份來改時名稱可以不變。"""
        mine = await self._repo.owned(user_id)
        taken = {a.name.casefold() for a in mine}
        return [*mine, *(b for b in BUILTIN if b.name.casefold() not in taken)]

    async def names(self, user_id: int, scope: Scope) -> list[str]:
        """這裡可以指定的助理；沒有開放時是空的。"""
        if not await self.enabled(user_id, scope):
            return []
        return [a.name for a in await self.available(user_id)]

    async def chosen(self, user_id: int, scope: Scope) -> AnyAssistant | None:
        """「在這裡都用它」選的；None 是一般的 bot。"""
        return await self._find(user_id, await self._repo.chosen(user_id, place_id(scope)))

    async def choose(self, user_id: int, scope: Scope, key: str | None) -> bool:
        """在這裡都用這一個；None 是恢復成一般的 bot。不是自己的或已經刪除時回傳 False。"""
        if key is not None and await self._find(user_id, key) is None:
            return False
        await self._repo.choose(user_id, place_id(scope), key)
        return True

    async def _find(self, user_id: int, key: str | None) -> AnyAssistant | None:
        if key is None:
            return None
        usable: tuple[AnyAssistant, ...] = (*BUILTIN, *await self._repo.owned(user_id))
        return next((a for a in usable if a.key == key), None)

    async def pick(
        self, inbound: InboundMessage, *, own_card: bool = False, card: str | None = None
    ) -> InboundMessage | str:
        """決定這次用哪個助理，填進 `persona` 與 `scope.assistant`；字串是不能回答的原因。

        順序：指定的名稱 → 接續自己的卡片時用那張卡的（`card`，None 是一般的 bot）
        → 「在這裡都用它」。後兩種的助理已經刪除時，照一般的 bot 回答。
        """
        try:
            if not await self.enabled(inbound.user.id, inbound.scope):
                return inbound if inbound.assistant is None else CLOSED
            return await self._pick(inbound, own_card, card)
        except Exception as exc:
            # 不能改用一般的 bot 回答：會讀寫到另一段對話
            log.error("assistant_pick_failed", error=type(exc).__name__)
            return PICK_FAILED

    async def _pick(
        self, inbound: InboundMessage, own_card: bool, card: str | None
    ) -> InboundMessage | str:
        user_id = inbound.user.id
        if inbound.assistant is not None:
            usable = await self.available(user_id)
            wanted = _name(inbound.assistant).casefold()
            found = next((a for a in usable if a.name.casefold() == wanted), None)
            if found is None:
                return f"{NOT_FOUND}你可以用的有：{'、'.join(a.name for a in usable)}"
        else:
            found = (
                await self._find(user_id, card)
                if own_card
                else await self.chosen(user_id, inbound.scope)
            )
            if found is None:
                return inbound
        model = None if found.model_id is None else str(found.model_id)
        return replace(
            inbound,
            scope=replace(inbound.scope, assistant=found.key),
            persona=Persona(found.name, found.icon, found.persona, model),
        )
