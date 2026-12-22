"""`skills` 的 repository：使用者自建的 Skill（06 §3.4、#322）。

只負責讀寫、每人的數量上限與名稱不重複；格式檢查與內容審查在 `skills/custom.py`。
每個方法都帶 `owner_id`：只能讀寫自己的。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import SkillShare, UserSkill


@dataclass(frozen=True, slots=True)
class StoredSkill:
    id: int
    name: str
    description: str
    body: str


SaveResult = Literal["saved", "duplicate", "full", "missing"]


class SkillRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def owned(self, owner_id: int) -> list[StoredSkill]:
        """依名稱排序：同一份清單 prompt 快取才命中。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(UserSkill).where(UserSkill.owner_id == owner_id).order_by(UserSkill.name)
            )
            return [StoredSkill(r.id, r.name, r.description, r.body) for r in rows]

    async def save(
        self,
        owner_id: int,
        skill_id: int | None,
        *,
        name: str,
        description: str,
        body: str,
        limit: int,
        now: datetime,
    ) -> SaveResult:
        """`skill_id` 是 None 時新增，否則修改自己的那一個（不是自己的當成不存在）。"""
        async with self._sessions.begin() as session:
            # 不改內容的 UPDATE：先取得寫入鎖，同時送出兩次時數量與名稱的檢查才準
            await session.execute(update(UserSkill).values(id=UserSkill.id))
            mine = UserSkill.owner_id == owner_id
            same = await session.scalar(select(UserSkill.id).where(mine, UserSkill.name == name))
            if same is not None and same != skill_id:
                return "duplicate"
            if skill_id is None:
                count = await session.scalar(select(func.count(UserSkill.id)).where(mine)) or 0
                if count >= limit:
                    return "full"
                row = UserSkill(owner_id=owner_id, created_at=now)
                session.add(row)
            else:
                found = await session.scalar(
                    select(UserSkill).where(mine, UserSkill.id == skill_id)
                )
                if found is None:
                    return "missing"
                row = found
            row.name, row.description, row.body, row.updated_at = name, description, body, now
            return "saved"

    async def delete(self, owner_id: int, skill_id: int) -> bool:
        """分享到伺服器的副本也一起刪。"""
        async with self._sessions.begin() as session:
            mine = select(UserSkill.id).where(
                UserSkill.owner_id == owner_id, UserSkill.id == skill_id
            )
            await session.execute(delete(SkillShare).where(SkillShare.skill_id.in_(mine)))
            deleted = await session.scalar(
                delete(UserSkill)
                .where(UserSkill.owner_id == owner_id, UserSkill.id == skill_id)
                .returning(UserSkill.id)
            )
            return deleted is not None
