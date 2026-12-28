"""使用者自建的 Skill（06 §3.4、#322）：檢查、內容審查、儲存，與 Agent 要用的清單。

- 只有名稱、一行說明與步驟內容，不宣告工具、沒有參考檔。
- 說明會進入每次提問的 prompt，所以要短、每人的數量有上限。
- 存之前名稱、說明與內容都經過內容審查；審查無法使用時不存（fail-closed）。
  審查擋的是違規內容，不保證擋得住 prompt injection：內文照樣標成使用者提供的指示，不擴權。
- 分享到伺服器要由 Developer 看過全文後核准（#651），伺服器管理員只能下架；
  權限由呼叫端（Discord 面板）檢查。
"""

import unicodedata
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime

from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import (
    ModerationEvent,
    ViolationLog,
    cleared,
    penalty_reply,
    report,
)
from shield_ai.skills.loader import Skill
from shield_ai.storage.skill_shares import APPROVED, PENDING, Share, SkillShareRepo
from shield_ai.storage.skills import SkillRepo, StoredSkill

USER_SKILLS_FLAG = "skills.user"
"""關掉時所有使用者自建的 Skill 都不載入；內建的不受影響。"""
MAX_CUSTOM_NAME = 32
MAX_CUSTOM_DESCRIPTION = 100
MAX_CUSTOM_BODY = 4_000
"""Discord 輸入框的上限。"""
MAX_PER_USER = 10
MAX_PER_GUILD = 20
"""每個伺服器最多核准幾個。"""

BAD_NAME = (
    f"名稱要是 1～{MAX_CUSTOM_NAME} 個字，只能用文字、數字、`-` 和 `_`，不能有空白或其他符號。"
)
BUILTIN_NAME = "這個名稱和內建技能相同，請換一個。"
BAD_DESCRIPTION = f"說明要是一行、1～{MAX_CUSTOM_DESCRIPTION} 個字。"
BAD_BODY = f"內容要是 1～{MAX_CUSTOM_BODY:,} 個字。"
DUPLICATE = "你已經有同名的技能，請換一個名稱。"
FULL = f"每個人最多 {MAX_PER_USER} 個技能，請先刪掉不用的。"
MISSING = "找不到這個技能，可能已經刪除。"
UNAVAILABLE = "內容審查暫時無法使用，所以沒有儲存，請稍後再試。"
SHARE_MISSING = "這個分享已經處理過、重新送審或刪除了，請重新整理。"
SHARE_DUPLICATE = "這個伺服器已經有同名的技能，請先下架原本的，或請作者換一個名稱再送審。"
SHARE_FULL = f"每個伺服器最多 {MAX_PER_GUILD} 個分享的技能，請先下架不用的。"
BLOCKED = "⚠️ 這個技能的內容不符合使用規範，所以沒有儲存。"


@dataclass(frozen=True, slots=True)
class SkillDraft:
    name: str
    description: str
    body: str


def _normalize(draft: SkillDraft) -> SkillDraft:
    return SkillDraft(
        unicodedata.normalize("NFKC", draft.name).strip(),
        draft.description.strip(),
        draft.body.strip(),
    )


class UserSkills:
    def __init__(
        self,
        repo: SkillRepo,
        shares: SkillShareRepo,
        moderator: Moderator | None,
        violations: ViolationLog | None,
        *,
        builtin: Collection[str],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """`builtin` 是內建 Skill 的名稱。`moderator` 是 None（只限本機開發）時不審查。"""
        self._repo = repo
        self._shares = shares
        self._moderator = moderator
        self._violations = violations
        self._builtin = {n.casefold() for n in builtin}
        self._clock = clock

    async def owned(self, user_id: int) -> list[StoredSkill]:
        """自己建立的，給管理畫面用。"""
        return await self._repo.owned(user_id)

    async def available(self, user_id: int, guild_id: int | None) -> list[Skill]:
        """這位使用者在這裡能用的自建 Skill，給 Agent 用：伺服器核准的，再來是自己的。

        同名時自己的優先；私訊只有自己的。伺服器核准的裡面自己分享的，用自己目前的版本。
        """
        mine = await self._repo.owned(user_id)
        names, ids = {s.name for s in mine}, {s.id for s in mine}
        shared = [] if guild_id is None else await self._shares.listed(guild_id, APPROVED)
        return [
            *(
                Skill(s.name, s.description, s.body, shared=True)
                for s in shared
                if s.skill_id not in ids and s.name not in names
            ),
            *(Skill(s.name, s.description, s.body) for s in mine),
        ]

    async def save(
        self,
        user_id: int,
        draft: SkillDraft,
        *,
        guild_id: int | None,
        channel_id: int,
        skill_id: int | None = None,
    ) -> str | None:
        """新增（`skill_id` 是 None）或修改自己的 Skill。

        成功時回傳 None，否則回傳要給使用者看的原因。`guild_id`、`channel_id` 只給審查事件用。
        """
        draft = _normalize(draft)
        if (problem := self._check(draft)) is not None:
            return problem
        if (refusal := await self._screen(user_id, draft, guild_id, channel_id)) is not None:
            return refusal
        result = await self._repo.save(
            user_id,
            skill_id,
            name=draft.name,
            description=draft.description,
            body=draft.body,
            limit=MAX_PER_USER,
            now=self._clock(),
        )
        return {"saved": None, "duplicate": DUPLICATE, "full": FULL, "missing": MISSING}[result]

    async def delete(self, user_id: int, skill_id: int) -> bool:
        return await self._repo.delete(user_id, skill_id)

    # ── 分享到伺服器 ──

    async def approved(self, guild_id: int) -> list[Share]:
        return await self._shares.listed(guild_id, APPROVED)

    async def pending(self, guild_id: int) -> list[Share]:
        return await self._shares.listed(guild_id, PENDING)

    async def everywhere(self, limit: int) -> tuple[list[Share], list[Share]]:
        """所有伺服器等待中的、最近核准的分享，各最多 `limit` 個，給 Developer 審核用。"""
        return (
            await self._shares.everywhere(PENDING, limit),
            await self._shares.everywhere(APPROVED, limit),
        )

    async def pending_count(self) -> int:
        """所有伺服器等待審核的分享有幾個。"""
        return await self._shares.pending_count()

    async def share_statuses(self, user_id: int, guild_id: int) -> dict[int, set[str]]:
        """自己的 Skill 在這個伺服器的審核狀態。"""
        return await self._shares.statuses(user_id, guild_id)

    async def share(self, user_id: int, skill_id: int, guild_id: int) -> str | None:
        """把自己的 Skill 目前的內容送給這個伺服器審核。成功時回傳 None，否則是原因（以下相同）。

        內容在儲存時已經審查過，這裡送的就是存著的那一份。
        """
        done = await self._shares.request(user_id, skill_id, guild_id, now=self._clock())
        return None if done else MISSING

    async def approve(self, guild_id: int, share_id: int, *, actor_id: int) -> str | None:
        result = await self._shares.approve(
            guild_id, share_id, actor_id=actor_id, limit=MAX_PER_GUILD, now=self._clock()
        )
        return {
            "approved": None,
            "missing": SHARE_MISSING,
            "duplicate": SHARE_DUPLICATE,
            "full": SHARE_FULL,
        }[result]

    async def reject(self, guild_id: int, share_id: int, *, actor_id: int) -> str | None:
        done = await self._shares.reject(guild_id, share_id, actor_id=actor_id, now=self._clock())
        return None if done else SHARE_MISSING

    async def unshare(self, guild_id: int, share_id: int, *, actor_id: int) -> str | None:
        """伺服器管理員或 Developer 下架核准過的分享。"""
        done = await self._shares.remove(guild_id, share_id, actor_id=actor_id, now=self._clock())
        return None if done else SHARE_MISSING

    def _check(self, draft: SkillDraft) -> str | None:
        # 名稱不能有空白：`&技能 執行 <名稱> <內容>` 用空白分隔
        if not 0 < len(draft.name) <= MAX_CUSTOM_NAME or not all(
            c.isalnum() or c in "-_" for c in draft.name
        ):
            return BAD_NAME
        if draft.name.casefold() in self._builtin:
            return BUILTIN_NAME
        if (
            not 0 < len(draft.description) <= MAX_CUSTOM_DESCRIPTION
            or len(draft.description.splitlines()) != 1
        ):
            return BAD_DESCRIPTION
        if not 0 < len(draft.body) <= MAX_CUSTOM_BODY:
            return BAD_BODY
        return None

    async def _screen(
        self, user_id: int, draft: SkillDraft, guild_id: int | None, channel_id: int
    ) -> str | None:
        if self._moderator is None:
            return None
        text = f"{draft.name}\n{draft.description}\n\n{draft.body}"
        try:
            # 存下來之後會一直用：fail-open 期間也不放行（02 §4.3，和自訂指令相同）
            verdict = await self._moderator.check(text, allow_fail_open=False)
        except ModerationUnavailable:
            return UNAVAILABLE
        if verdict.action is Action.ALLOW:
            return None
        if verdict.action is Action.BLOCK and await cleared(self._violations, user_id, text):
            return None  # 人工標成誤判的同一段內容（#598）
        penalty = await report(
            self._violations,
            ModerationEvent(
                user_id=user_id,
                guild_id=guild_id,
                channel_id=channel_id,
                session_id=None,
                target="input",
                verdict=verdict,
                content=text,
            ),
        )
        if verdict.action is not Action.BLOCK:
            return None
        return BLOCKED if penalty is None else penalty_reply(penalty)
