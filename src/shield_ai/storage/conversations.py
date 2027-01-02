"""對話資料表的 repository（01 §10：只有 `storage/` 碰 SQL）。

規則（閒置多久算結束、歷史帶多少）在 `memory/session.py`，這裡只負責讀寫。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, update
from sqlalchemy import text as sql
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import Conversation, ConversationAttachment, ConversationMessage

MAX_USER_ATTACHMENT_CHARS = 1_000_000
"""每位使用者所有對話的附件文字合計上限；超過從最舊的開始清掉文字（#126）。"""
MAX_DB_BYTES = 140 * 1024 * 1024
"""DB 超過這個大小就不存附件文字（09 §4「停止寫入非必要資料」）。"""


@dataclass(frozen=True, slots=True)
class ActiveConversation:
    id: int
    last_active_at: datetime


@dataclass(frozen=True, slots=True)
class StoredMessage:
    role: str
    content: str
    reasoning: str | None
    id: int = 0


@dataclass(frozen=True, slots=True)
class StoredTurn:
    """一輪問答的原文。"""

    question: str
    answer: str
    at: datetime


@dataclass(frozen=True, slots=True)
class Summary:
    """對話的滾動摘要（#259）：`upto` 是涵蓋到的最後一則訊息 id。"""

    text: str
    upto: int


@dataclass(frozen=True, slots=True)
class StoredAttachment:
    """跟著對話保存的附件文字（12 §3.1）。`text` 是 None 表示超過上限被清掉了。"""

    seq: int
    name: str
    kind: str
    size: int
    text: str | None
    label: str = ""
    media_type: str = ""
    note: str = ""
    pages: tuple[int, ...] = ()


def _open(user_id: int, place_id: int) -> tuple[ColumnElement[bool], ...]:
    """這位使用者在這個地方進行中的對話。"""
    return (
        Conversation.user_id == user_id,
        Conversation.place_id == place_id,
        Conversation.ended_at.is_(None),
    )


class ConversationRepo:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        max_user_attachment_chars: int = MAX_USER_ATTACHMENT_CHARS,
        max_db_bytes: int = MAX_DB_BYTES,
    ) -> None:
        self._sessions = sessions
        self._max_user_chars = max_user_attachment_chars
        self._max_db_bytes = max_db_bytes

    async def active(
        self, user_id: int, place_id: int, assistant: str | None = None
    ) -> ActiveConversation | None:
        """和這個助理（None 是一般的 bot）進行中的對話；同時有多段時取最新的。"""
        stmt = (
            select(Conversation.id, Conversation.last_active_at)
            .where(*_open(user_id, place_id), Conversation.assistant == assistant)
            .order_by(Conversation.id.desc())
            .limit(1)
        )
        async with self._sessions() as session:
            row = (await session.execute(stmt)).first()
        return None if row is None else ActiveConversation(row.id, row.last_active_at)

    async def any_for_user(self, user_id: int) -> bool:
        """這位使用者在任何地方有沒有過對話（第一次使用的引導，11 §3.1）。"""
        stmt = select(Conversation.id).where(Conversation.user_id == user_id).limit(1)
        async with self._sessions() as session:
            return (await session.execute(stmt)).first() is not None

    async def purge(self, now: datetime, *, days: int, shorter: Mapping[int, int]) -> int:
        """刪掉超過保留期限的對話（看最後一次對話的時間），回傳刪了幾段。

        `days` 是系統上限（09 §4）；`shorter` 是設定了更短天數的使用者（`user_id` → 天數）。
        附件與訊息先刪，不依賴 SQLite 的 foreign_keys PRAGMA。
        """
        groups: dict[int, list[int]] = {}
        for user_id, user_days in shorter.items():
            groups.setdefault(user_days, []).append(user_id)
        expired = or_(
            Conversation.last_active_at < now - timedelta(days=days),
            *(
                and_(
                    Conversation.user_id.in_(user_ids),
                    Conversation.last_active_at < now - timedelta(days=user_days),
                )
                for user_days, user_ids in groups.items()
            ),
        )
        ids = select(Conversation.id).where(expired)
        async with self._sessions.begin() as session:
            await session.execute(
                delete(ConversationAttachment).where(
                    ConversationAttachment.conversation_id.in_(ids)
                )
            )
            await session.execute(
                delete(ConversationMessage).where(ConversationMessage.conversation_id.in_(ids))
            )
            result = await session.execute(delete(Conversation).where(expired))
        return int(getattr(result, "rowcount", 0) or 0)

    async def end_active(
        self, user_id: int, place_id: int, assistant: str | None, now: datetime
    ) -> None:
        """結束和這個助理（None 是一般的 bot）的對話。"""
        where = (*_open(user_id, place_id), Conversation.assistant == assistant)
        async with self._sessions.begin() as session:
            await session.execute(update(Conversation).where(*where).values(ended_at=now))

    async def end_all(self, user_id: int, place_id: int, now: datetime) -> None:
        """結束在這個地方的所有對話，包含和每個助理的。"""
        where = _open(user_id, place_id)
        async with self._sessions.begin() as session:
            await session.execute(update(Conversation).where(*where).values(ended_at=now))

    async def recent_messages(self, conversation_id: int, limit: int) -> list[StoredMessage]:
        """最近 `limit` 則訊息，由舊到新。"""
        stmt = (
            select(ConversationMessage)
            .where(ConversationMessage.conversation_id == conversation_id)
            .order_by(ConversationMessage.id.desc())
            .limit(limit)
        )
        async with self._sessions() as session:
            rows = (await session.scalars(stmt)).all()
        return [StoredMessage(r.role, r.content, r.reasoning, r.id) for r in reversed(rows)]

    async def turns(self, user_id: int, place_id: int | None, limit: int) -> list[StoredTurn]:
        """這位使用者最近 `limit` 輪問答，由新到舊，包含已經結束的對話；
        `place_id` 是 None 時不限地方。"""
        where = [Conversation.user_id == user_id]
        if place_id is not None:
            where.append(Conversation.place_id == place_id)
        stmt = (
            select(
                ConversationMessage.conversation_id,
                ConversationMessage.role,
                ConversationMessage.content,
                ConversationMessage.created_at,
            )
            .join(Conversation, Conversation.id == ConversationMessage.conversation_id)
            .where(*where)
            .order_by(ConversationMessage.id.desc())
            .limit(limit * 2)
        )
        async with self._sessions() as session:
            rows = (await session.execute(stmt)).all()
        found: list[StoredTurn] = []
        answers: dict[int, str] = {}
        for row in rows:
            if row.role == "assistant":
                answers[row.conversation_id] = row.content
            elif (answer := answers.pop(row.conversation_id, None)) is not None:
                found.append(StoredTurn(row.content, answer, row.created_at))
        return found

    async def messages_between(
        self, conversation_id: int, after: int | None, before: int
    ) -> list[StoredMessage]:
        """id 在 (`after`, `before`) 之間的訊息，由舊到新；`after` 是 None 時從第一則開始。"""
        stmt = (
            select(ConversationMessage)
            .where(
                ConversationMessage.conversation_id == conversation_id,
                ConversationMessage.id > (after or 0),
                ConversationMessage.id < before,
            )
            .order_by(ConversationMessage.id)
        )
        async with self._sessions() as session:
            rows = (await session.scalars(stmt)).all()
        return [StoredMessage(r.role, r.content, r.reasoning, r.id) for r in rows]

    async def summary(self, conversation_id: int) -> Summary | None:
        stmt = select(Conversation.summary, Conversation.summary_upto).where(
            Conversation.id == conversation_id
        )
        async with self._sessions() as session:
            row = (await session.execute(stmt)).first()
        if row is None or row.summary is None or row.summary_upto is None:
            return None
        return Summary(row.summary, row.summary_upto)

    async def set_summary(self, conversation_id: int, summary: Summary) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(Conversation)
                .where(Conversation.id == conversation_id)
                .values(summary=summary.text, summary_upto=summary.upto)
            )

    async def add_turn(
        self,
        conversation_id: int | None,
        *,
        user_id: int,
        place_id: int,
        guild_id: int | None,
        question: str,
        answer: str,
        reasoning: str | None,
        now: datetime,
        attachments: Sequence[StoredAttachment] = (),
        assistant: str | None = None,
    ) -> int:
        """保存一輪問答與這輪的附件文字（同一個交易）；`conversation_id` 是 None 時先建立新對話。

        開始時沒有對話、保存時卻有了：同時問的另一題先回答完，接在它的對話後面（#569），
        不然兩題各開一段對話，之後只接得上其中一段。回傳對話 id。
        """
        async with self._sessions.begin() as session:
            if conversation_id is None:
                conversation_id = await session.scalar(
                    select(Conversation.id)
                    .where(*_open(user_id, place_id), Conversation.assistant == assistant)
                    .order_by(Conversation.id.desc())
                    .limit(1)
                )
            if conversation_id is None:
                conversation = Conversation(
                    user_id=user_id,
                    place_id=place_id,
                    guild_id=guild_id,
                    assistant=assistant,
                    created_at=now,
                    last_active_at=now,
                )
                session.add(conversation)
                await session.flush()
                conversation_id = conversation.id
            else:
                await session.execute(
                    update(Conversation)
                    .where(Conversation.id == conversation_id)
                    .values(last_active_at=now)
                )
            asked = ConversationMessage(
                conversation_id=conversation_id, role="user", content=question, created_at=now
            )
            session.add_all(
                [
                    asked,
                    ConversationMessage(
                        conversation_id=conversation_id,
                        role="assistant",
                        content=answer,
                        reasoning=reasoning,
                        created_at=now,
                    ),
                ]
            )
            if attachments and await self._db_bytes(session) <= self._max_db_bytes:
                await session.flush()
                # 同一個地方同時跑兩個有附件的回合時編號會重複：先存的留著，問答照常保存
                taken = set(
                    await session.scalars(
                        select(ConversationAttachment.seq).where(
                            ConversationAttachment.conversation_id == conversation_id
                        )
                    )
                )
                session.add_all(
                    _attachment_row(conversation_id, asked.id, a, now)
                    for a in attachments
                    if a.seq not in taken
                )
                await session.flush()
                await self._trim(session, user_id)
        return conversation_id

    async def next_seq(self, conversation_id: int) -> int:
        """這段對話下一個附件的編號（整段對話連續編號）。"""
        stmt = select(func.max(ConversationAttachment.seq)).where(
            ConversationAttachment.conversation_id == conversation_id
        )
        async with self._sessions() as session:
            last = (await session.execute(stmt)).scalar_one()
        return (last or 0) + 1

    async def attachment(self, conversation_id: int, seq: int) -> StoredAttachment | None:
        stmt = select(ConversationAttachment).where(
            ConversationAttachment.conversation_id == conversation_id,
            ConversationAttachment.seq == seq,
        )
        async with self._sessions() as session:
            row = (await session.scalars(stmt)).first()
        if row is None:
            return None
        return StoredAttachment(
            row.seq,
            row.name,
            row.kind,
            row.size,
            row.text,
            label=row.label or "",
            media_type=row.media_type or "",
            note=row.note or "",
            pages=tuple(row.pages or ()),
        )

    @staticmethod
    async def _db_bytes(session: AsyncSession) -> int:
        page_count = (await session.execute(sql("PRAGMA page_count"))).scalar_one()
        page_size = (await session.execute(sql("PRAGMA page_size"))).scalar_one()
        return int(page_count) * int(page_size)

    async def _trim(self, session: AsyncSession, user_id: int) -> None:
        """這位使用者的附件文字合計超過上限時，從最舊的開始清掉文字（列保留）。"""
        stmt = (
            select(ConversationAttachment.id, ConversationAttachment.chars)
            .join(Conversation, Conversation.id == ConversationAttachment.conversation_id)
            .where(Conversation.user_id == user_id, ConversationAttachment.text.is_not(None))
            .order_by(ConversationAttachment.id.desc())
        )
        total, over = 0, []
        for row in (await session.execute(stmt)).all():
            total += row.chars
            if total > self._max_user_chars:
                over.append(row.id)
        if over:
            await session.execute(
                update(ConversationAttachment)
                .where(ConversationAttachment.id.in_(over))
                .values(text=None, pages=None)
            )


def _attachment_row(
    conversation_id: int, message_id: int, a: StoredAttachment, now: datetime
) -> ConversationAttachment:
    return ConversationAttachment(
        conversation_id=conversation_id,
        message_id=message_id,
        seq=a.seq,
        name=a.name,
        kind=a.kind,
        label=a.label or None,
        media_type=a.media_type or None,
        size=a.size,
        chars=len(a.text or ""),
        note=a.note or None,
        pages=list(a.pages) or None,
        text=a.text,
        created_at=now,
    )
