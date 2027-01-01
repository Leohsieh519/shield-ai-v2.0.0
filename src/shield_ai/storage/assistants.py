"""`assistants` 與 `assistant_choices` 的 repository（01 §5.11、#724）。

只負責讀寫、每人的數量上限與名稱不重複；格式檢查與內容審查在 `assistants/custom.py`。
每個方法都帶 `owner_id` / `user_id`：只能讀寫自己的。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import Assistant, AssistantChoice


@dataclass(frozen=True, slots=True)
class AssistantDraft:
    name: str
    icon: str
    persona: str
    model_id: int | None = None
    """`models.id`；None 是用使用者平常的模型。"""


@dataclass(frozen=True, slots=True)
class StoredAssistant(AssistantDraft):
    id: int = 0

    @property
    def key(self) -> str:
        return user_key(self.id)


SaveResult = Literal["saved", "duplicate", "full", "missing"]


def user_key(assistant_id: int) -> str:
    """`conversations.assistant`、`assistant_choices.assistant` 裡的寫法。

    也放進「接著問」按鈕的 `custom_id`，所以不能有 `:`。
    """
    return f"user.{assistant_id}"


class AssistantRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def owned(self, owner_id: int) -> list[StoredAssistant]:
        """依名稱排序。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Assistant).where(Assistant.owner_id == owner_id).order_by(Assistant.name)
            )
            return [StoredAssistant(r.name, r.icon, r.persona, r.model_id, r.id) for r in rows]

    async def save(
        self,
        owner_id: int,
        assistant_id: int | None,
        draft: AssistantDraft,
        *,
        limit: int,
        now: datetime,
    ) -> SaveResult:
        """`assistant_id` 是 None 時新增，否則修改自己的那一個（不是自己的當成不存在）。

        名稱不分大小寫：使用時是用名稱找的。
        """
        async with self._sessions.begin() as session:
            # 不改內容的 UPDATE：先取得寫入鎖，同時送出兩次時數量與名稱的檢查才準
            await session.execute(update(Assistant).values(id=Assistant.id))
            query = select(Assistant).where(Assistant.owner_id == owner_id)
            mine = {r.id: r for r in await session.scalars(query)}
            name = draft.name.casefold()
            if any(r.name.casefold() == name for i, r in mine.items() if i != assistant_id):
                return "duplicate"
            if assistant_id is None:
                if len(mine) >= limit:
                    return "full"
                row = Assistant(owner_id=owner_id, created_at=now)
                session.add(row)
            elif assistant_id in mine:
                row = mine[assistant_id]
            else:
                return "missing"
            row.name, row.icon, row.persona = draft.name, draft.icon, draft.persona
            row.model_id, row.updated_at = draft.model_id, now
            return "saved"

    async def delete(self, owner_id: int, assistant_id: int) -> bool:
        """選了它的地方一起恢復成一般的 bot；和它的對話照保留期限刪除。"""
        async with self._sessions.begin() as session:
            deleted = await session.scalar(
                delete(Assistant)
                .where(Assistant.owner_id == owner_id, Assistant.id == assistant_id)
                .returning(Assistant.id)
            )
            if deleted is None:
                return False
            await session.execute(
                delete(AssistantChoice).where(AssistantChoice.assistant == user_key(assistant_id))
            )
            return True

    async def chosen(self, user_id: int, place_id: int) -> str | None:
        """在這個地方固定用哪個助理。"""
        async with self._sessions() as session:
            row = await session.get(AssistantChoice, (user_id, place_id))
            return None if row is None else row.assistant

    async def choose(self, user_id: int, place_id: int, assistant: str | None) -> None:
        """None 是恢復成一般的 bot。"""
        async with self._sessions.begin() as session:
            if assistant is None:
                await session.execute(
                    delete(AssistantChoice).where(
                        AssistantChoice.user_id == user_id, AssistantChoice.place_id == place_id
                    )
                )
                return
            await session.merge(
                AssistantChoice(user_id=user_id, place_id=place_id, assistant=assistant)
            )
