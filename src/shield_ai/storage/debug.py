"""除錯模式（02 §3.0、§6、#132）的 repository：狀態在 `runtime_settings`，查看讀對話資料表。

key 是 `debug:<user_id>`，值是 `{"until": ISO 時間（含時區）, "reason": 原因}`（關閉後是 `None`）。
到期在**讀取時**比對；值看不懂、沒有時區、已到期，一律當成沒開。
開啟、關閉、每次查看都和稽核在同一個交易裡（稽核寫不進去就不給看，原文不進稽核）。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil
from typing import Any

from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import (
    Conversation,
    ConversationMessage,
    RuntimeSetting,
    UserProfile,
)

KEY_PREFIX = "debug:"
PAGE_MESSAGES = 6
"""一頁幾則訊息。"""
LIST_CONVERSATIONS = 10
"""可以選的對話數（最近的 N 段）。"""
SHOWN_ROLES = ("user", "assistant")
"""只顯示使用者與 bot 的訊息；工具輸出與附件內容不顯示。"""


@dataclass(frozen=True, slots=True)
class DebugSession:
    user_id: int
    until: datetime
    reason: str


@dataclass(frozen=True, slots=True)
class DebugConversation:
    id: int
    last_active_at: datetime
    guild_id: int | None
    messages: int


@dataclass(frozen=True, slots=True)
class DebugMessage:
    role: str
    content: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class DebugPage:
    conversations: list[DebugConversation]
    """最近的對話，新的在前。"""
    conversation_id: int | None
    """正在看的對話；這位使用者沒有保留中的對話時是 `None`。"""
    until: datetime
    """除錯模式的到期時間。"""
    page: int
    """0 是最新的一頁。"""
    pages: int
    messages: list[DebugMessage]
    """這一頁的訊息，由舊到新。"""


def _parse(user_id: int, value: Any, now: datetime) -> DebugSession | None:
    if not isinstance(value, dict):
        return None
    try:
        until = datetime.fromisoformat(value["until"])
        reason = str(value["reason"])
    except (KeyError, TypeError, ValueError):
        return None
    # 沒有時區的時間不知道是哪一區，不採用；剛好到期就是到期
    if until.tzinfo is None or until <= now:
        return None
    return DebugSession(user_id, until, reason)


async def _locked(session: AsyncSession, user_id: int) -> RuntimeSetting | None:
    """取得寫入鎖後再讀狀態，到交易結束前別人都改不了。

    SQLite 驅動到第一次**寫入**才開始交易；先讀再寫的話，兩個同時的操作會讀到同一個舊狀態。
    所以先做一次不改內容的 UPDATE。
    """
    key = f"{KEY_PREFIX}{user_id}"
    await session.execute(update(RuntimeSetting).where(RuntimeSetting.key == key).values(key=key))
    return await session.get(RuntimeSetting, key)


class DebugRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], *, retention_days: int) -> None:
        """`retention_days` 是對話保留天數的系統上限；使用者設得更短時用他自己的。"""
        self._sessions = sessions
        self._retention_days = retention_days

    async def active(self, now: datetime) -> list[DebugSession]:
        """目前有效的除錯模式，快到期的在前。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(RuntimeSetting).where(RuntimeSetting.key.startswith(KEY_PREFIX))
            )
            found = [
                _parse(int(row.key.removeprefix(KEY_PREFIX)), row.value, now)
                for row in rows
                if row.key.removeprefix(KEY_PREFIX).isdecimal()
            ]
        return sorted((s for s in found if s), key=lambda s: (s.until, s.user_id))

    async def enable(
        self, user_id: int, until: datetime, reason: str, *, actor_id: int, now: datetime
    ) -> None:
        """開啟（已經開著時改成新的到期時間與原因）。"""
        value = {"until": until.isoformat(), "reason": reason}
        async with self._sessions.begin() as session:
            row = await _locked(session, user_id)
            old = None if row is None else row.value
            await session.merge(
                RuntimeSetting(
                    key=f"{KEY_PREFIX}{user_id}", value=value, updated_by=actor_id, updated_at=now
                )
            )
            add_audit(
                session, Change(actor_id, "debug.on", f"user:{user_id}", reason), old, value, now
            )

    async def disable(self, user_id: int, *, actor_id: int, now: datetime) -> bool:
        """提前關閉；本來就沒開（或已到期）時不寫，回傳 False。"""
        async with self._sessions.begin() as session:
            row = await _locked(session, user_id)
            if row is None or _parse(user_id, row.value, now) is None:
                return False
            old = row.value
            row.value, row.updated_by, row.updated_at = None, actor_id, now
            add_audit(
                session, Change(actor_id, "debug.off", f"user:{user_id}", None), old, None, now
            )
        return True

    async def view(
        self, user_id: int, *, conversation_id: int | None, page: int, actor_id: int, now: datetime
    ) -> DebugPage | None:
        """讀這位使用者的對話，和 `debug.view` 稽核在同一個交易裡。

        同一個交易裡先確認除錯模式還沒到期（沒開、到期、看不懂都回傳 `None`，不讀也不寫稽核）；
        稽核寫不進去整個交易 rollback、丟出例外，不給看。稽核只記對話編號與頁數，不含原文。
        """
        async with self._sessions.begin() as session:
            row = await _locked(session, user_id)
            enabled = None if row is None else _parse(user_id, row.value, now)
            if enabled is None:
                return None
            # 過了保留期限、每日清理還沒刪到的也不給看（和 `ConversationRepo.purge` 同樣的算法）
            own_days = await session.scalar(
                select(UserProfile.retention_days).where(UserProfile.user_id == user_id)
            )
            days = min(self._retention_days, self._retention_days if own_days is None else own_days)
            kept = (
                Conversation.user_id == user_id,
                Conversation.last_active_at >= now - timedelta(days=days),
            )
            counted = func.count(ConversationMessage.id)
            listed = await session.execute(
                select(Conversation.id, Conversation.last_active_at, Conversation.guild_id, counted)
                .outerjoin(
                    ConversationMessage,
                    and_(
                        ConversationMessage.conversation_id == Conversation.id,
                        ConversationMessage.role.in_(SHOWN_ROLES),
                    ),
                )
                .where(*kept)
                .group_by(Conversation.id)
                .order_by(Conversation.last_active_at.desc(), Conversation.id.desc())
                .limit(LIST_CONVERSATIONS)
            )
            conversations = [DebugConversation(*r) for r in listed.all()]
            # 要看的對話一定要是這位使用者、還在保留期限內的（選單的值是使用者端送來的）
            owned = {c.id for c in conversations} | set(
                await session.scalars(
                    select(Conversation.id).where(Conversation.id == conversation_id, *kept)
                )
            )
            if conversation_id is None or conversation_id not in owned:
                conversation_id = conversations[0].id if conversations else None
            messages: list[DebugMessage] = []
            pages = 1
            if conversation_id is not None:
                shown = (
                    ConversationMessage.conversation_id == conversation_id,
                    ConversationMessage.role.in_(SHOWN_ROLES),
                )
                total = await session.scalar(select(func.count()).where(*shown))
                pages = max(1, ceil((total or 0) / PAGE_MESSAGES))
                page = min(max(page, 0), pages - 1)
                rows = await session.scalars(
                    select(ConversationMessage)
                    .where(*shown)
                    .order_by(ConversationMessage.id.desc())
                    .offset(page * PAGE_MESSAGES)
                    .limit(PAGE_MESSAGES)
                )
                messages = [DebugMessage(m.role, m.content, m.created_at) for m in rows][::-1]
            else:
                page = 0
            change = Change(actor_id, "debug.view", f"user:{user_id}", None)
            add_audit(session, change, None, {"conversation": conversation_id, "page": page}, now)
        return DebugPage(conversations, conversation_id, enabled.until, page, pages, messages)
