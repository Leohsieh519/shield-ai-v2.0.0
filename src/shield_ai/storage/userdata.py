"""🔒 隱私分頁的「匯出 / 刪除我的所有資料」與對話保留天數（10 §3、#135）。

刪除的範圍是 10 §3 列的「記憶、對話、設定」：瀏覽器 profile、鑰匙圈、連接器授權還沒有資料表，
做那些功能時要加進 `DELETED`。保留的是不含內容、用來計費與防濫用的紀錄（`KEPT`）：
刪掉會讓配額與審查紀錄歸零。
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Table, delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import (
    AgentSession,
    Base,
    BetaAccess,
    Conversation,
    ConversationAttachment,
    ConversationMessage,
    Flag,
    Memory,
    ModerationEvent,
    UsageEvent,
    User,
    UserGuildProfile,
    UserModelPref,
    UserProfile,
)

DELETED: tuple[type[Base], ...] = (
    UserProfile,
    UserGuildProfile,
    Memory,
    Conversation,  # 訊息與附件文字跟著 CASCADE 刪除
    AgentSession,
    UserModelPref,
    Flag,
)
KEPT: tuple[type[Base], ...] = (UsageEvent, ModerationEvent, User, BetaAccess)
"""用量（配額）、審查事件、角色與內測名單：不含使用者寫的內容，刪掉等於重置限制。"""


def _plain(row: Base) -> dict[str, Any]:
    table: Table = row.__table__  # type: ignore[assignment]
    return {
        c.name: v.isoformat() if isinstance(v, datetime) else v
        for c in table.columns
        if not isinstance(v := getattr(row, c.key), bytes)
    }


def _mine(model: type[Base], user_id: int) -> Any:
    if model is Memory:
        return (Memory.owner_type == "user") & (Memory.owner_id == user_id)
    if model is Flag:
        return (Flag.scope == "user") & (Flag.scope_id == user_id)
    return model.user_id == user_id  # type: ignore[attr-defined]


class UserDataRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def export(self, user_id: int) -> dict[str, Any]:
        """所有 `DELETED` 資料表裡這位使用者的資料；對話附上訊息與附件文字。"""
        out: dict[str, Any] = {}
        async with self._sessions() as session:
            for model in DELETED:
                rows = (await session.scalars(select(model).where(_mine(model, user_id)))).all()
                out[model.__tablename__] = [_plain(r) for r in rows]
            for conv in out[Conversation.__tablename__]:
                for model in (ConversationMessage, ConversationAttachment):
                    rows = (
                        await session.scalars(
                            select(model)
                            .where(model.conversation_id == conv["id"])
                            .order_by(model.id)
                        )
                    ).all()
                    conv[model.__tablename__] = [_plain(r) for r in rows]
        return out

    async def delete(self, user_id: int) -> None:
        async with self._sessions.begin() as session:
            for model in DELETED:
                await session.execute(delete(model).where(_mine(model, user_id)))

    async def prune_messages(self, before: datetime, user_ids: Sequence[int] | None = None) -> int:
        """刪掉 `before` 之前就沒再使用的對話內容（訊息與附件文字），`user_ids` 是 None 時不分人。

        對話列本身留著（沒有內容），「第一次使用」的判斷不受影響（11 §3.1）。
        """
        convs = select(Conversation.id).where(Conversation.last_active_at < before)
        if user_ids is not None:
            convs = convs.where(Conversation.user_id.in_(user_ids))
        async with self._sessions.begin() as session:
            result = await session.execute(
                delete(ConversationMessage).where(ConversationMessage.conversation_id.in_(convs))
            )
        return int(result.rowcount)  # type: ignore[attr-defined]
