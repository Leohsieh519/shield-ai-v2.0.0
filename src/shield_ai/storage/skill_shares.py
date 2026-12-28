"""`skill_shares` 的 repository：把自己的 Skill 分享到伺服器，經過審核才生效（06 §3.4、#322）。

- 存的是**送審時的內容副本**：核准後再編輯，伺服器用的仍是核准過的那一份，要更新就重新送審。
- 同一個 Skill 在同一個伺服器最多一筆等待中、一筆核准的；重新送審期間舊版照用。
- 核准、拒絕、下架和稽核在同一個交易裡（`add_audit`）；稽核只記編號，不記內容。
  誰可以審核由呼叫端檢查；這裡只確保動到的是那個伺服器的。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import SkillShare, UserSkill

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
"""沒有核准，或核准後被下架。"""


@dataclass(frozen=True, slots=True)
class Share:
    id: int
    skill_id: int
    owner_id: int
    status: str
    name: str
    description: str
    body: str
    guild_id: int


def _share(row: SkillShare, owner_id: int) -> Share:
    return Share(
        row.id,
        row.skill_id,
        owner_id,
        row.status,
        row.name,
        row.description,
        row.body,
        row.guild_id,
    )


ApproveResult = Literal["approved", "missing", "duplicate", "full"]


async def _lock(session: AsyncSession) -> None:
    """不改內容的 UPDATE：先取得寫入鎖，同時按兩次時狀態、數量與名稱的檢查才準。"""
    await session.execute(update(SkillShare).values(id=SkillShare.id))


async def _find(
    session: AsyncSession, guild_id: int, share_id: int, status: str
) -> SkillShare | None:
    row = await session.scalar(
        select(SkillShare).where(
            SkillShare.id == share_id,
            SkillShare.guild_id == guild_id,
            SkillShare.status == status,
        )
    )
    return row


class SkillShareRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def listed(self, guild_id: int, status: str) -> list[Share]:
        """這個伺服器某個狀態的分享。核准的依名稱排序（prompt 快取才命中），其他先送的在前。"""
        order = SkillShare.name if status == APPROVED else SkillShare.id
        async with self._sessions() as session:
            rows = await session.execute(
                select(SkillShare, UserSkill.owner_id)
                .join(UserSkill, UserSkill.id == SkillShare.skill_id)
                .where(SkillShare.guild_id == guild_id, SkillShare.status == status)
                .order_by(order)
            )
            return [_share(r, owner_id) for r, owner_id in rows]

    async def everywhere(self, status: str, limit: int) -> list[Share]:
        """所有伺服器某個狀態的分享：等待中的先送的在前，核准的最近核准的在前。"""
        order = SkillShare.decided_at.desc() if status == APPROVED else SkillShare.id.asc()
        async with self._sessions() as session:
            rows = await session.execute(
                select(SkillShare, UserSkill.owner_id)
                .join(UserSkill, UserSkill.id == SkillShare.skill_id)
                .where(SkillShare.status == status)
                .order_by(order)
                .limit(limit)
            )
            return [_share(r, owner_id) for r, owner_id in rows]

    async def pending_count(self) -> int:
        """所有伺服器等待中的分享有幾個。"""
        async with self._sessions() as session:
            count = await session.scalar(
                select(func.count()).select_from(SkillShare).where(SkillShare.status == PENDING)
            )
            return count or 0

    async def statuses(self, owner_id: int, guild_id: int) -> dict[int, set[str]]:
        """自己的 Skill 在這個伺服器的狀態：Skill 編號 → 狀態。"""
        async with self._sessions() as session:
            rows = await session.execute(
                select(SkillShare.skill_id, SkillShare.status)
                .join(UserSkill, UserSkill.id == SkillShare.skill_id)
                .where(UserSkill.owner_id == owner_id, SkillShare.guild_id == guild_id)
            )
            found: dict[int, set[str]] = {}
            for skill_id, status in rows:
                found.setdefault(skill_id, set()).add(status)
            return found

    async def request(self, owner_id: int, skill_id: int, guild_id: int, *, now: datetime) -> bool:
        """送審目前的內容，取代上一次等待中或沒通過的；不是自己的 Skill 回傳 False。

        每次都是新的編號：Developer 看過舊的內容之後按核准，不會核准到新的內容。
        """
        async with self._sessions.begin() as session:
            await _lock(session)
            skill = await session.scalar(
                select(UserSkill).where(UserSkill.id == skill_id, UserSkill.owner_id == owner_id)
            )
            if skill is None:
                return False
            await session.execute(
                delete(SkillShare).where(
                    SkillShare.skill_id == skill_id,
                    SkillShare.guild_id == guild_id,
                    SkillShare.status != APPROVED,
                )
            )
            session.add(
                SkillShare(
                    skill_id=skill_id,
                    guild_id=guild_id,
                    status=PENDING,
                    name=skill.name,
                    description=skill.description,
                    body=skill.body,
                    requested_at=now,
                )
            )
            return True

    async def approve(
        self, guild_id: int, share_id: int, *, actor_id: int, limit: int, now: datetime
    ) -> ApproveResult:
        """核准等待中的分享，取代同一個 Skill 之前核准的版本。

        同一個伺服器裡核准的名稱不能重複（不分大小寫），數量不能超過 `limit`。
        """
        async with self._sessions.begin() as session:
            await _lock(session)
            row = await _find(session, guild_id, share_id, PENDING)
            if row is None:
                return "missing"
            others = (
                await session.scalars(
                    select(SkillShare.name).where(
                        SkillShare.guild_id == guild_id,
                        SkillShare.status == APPROVED,
                        SkillShare.skill_id != row.skill_id,
                    )
                )
            ).all()
            if row.name.casefold() in {n.casefold() for n in others}:
                return "duplicate"
            if len(others) >= limit:
                return "full"
            await session.execute(
                delete(SkillShare).where(
                    SkillShare.skill_id == row.skill_id,
                    SkillShare.guild_id == guild_id,
                    SkillShare.status == APPROVED,
                )
            )
            self._decide(session, row, APPROVED, "skill_share.approve", actor_id, now)
            return "approved"

    async def reject(self, guild_id: int, share_id: int, *, actor_id: int, now: datetime) -> bool:
        """拒絕等待中的分享；之前核准的版本不受影響。"""
        async with self._sessions.begin() as session:
            await _lock(session)
            row = await _find(session, guild_id, share_id, PENDING)
            if row is None:
                return False
            self._decide(session, row, REJECTED, "skill_share.reject", actor_id, now)
            return True

    async def remove(self, guild_id: int, share_id: int, *, actor_id: int, now: datetime) -> bool:
        """下架核准過的分享。"""
        async with self._sessions.begin() as session:
            await _lock(session)
            row = await _find(session, guild_id, share_id, APPROVED)
            if row is None:
                return False
            self._decide(session, row, REJECTED, "skill_share.remove", actor_id, now)
            return True

    @staticmethod
    def _decide(
        session: AsyncSession,
        row: SkillShare,
        status: str,
        action: str,
        actor_id: int,
        now: datetime,
    ) -> None:
        change = Change(actor_id, action, f"guild:{row.guild_id}:skill:{row.skill_id}", None)
        add_audit(session, change, row.status, status, now)
        row.status, row.decided_by, row.decided_at = status, actor_id, now
