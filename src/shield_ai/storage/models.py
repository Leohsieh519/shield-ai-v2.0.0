"""ORM 資料表。各 Phase 的 Issue 在這裡加資料表，再寫對應的 migration。"""

from datetime import datetime

from sqlalchemy import BigInteger, Float, ForeignKey, Index, Integer, MetaData, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from shield_ai.storage.types import CompressedText, UTCDateTime

# 約束一律有固定名稱：SQLite 的 ALTER 要靠 Alembic batch 模式重建資料表，
# 沒有名稱的約束之後無法刪除或修改。
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Conversation(Base):
    """一位使用者在一個地方的一段對話（11 §2.1、D11）。"""

    __tablename__ = "conversations"
    __table_args__ = (Index("ix_conversations_user_place", "user_id", "place_id", "ended_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    place_id: Mapped[int] = mapped_column(BigInteger)
    """討論串裡是 thread_id，否則是 channel_id（私訊是 DM channel）。"""
    guild_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    last_active_at: Mapped[datetime] = mapped_column(UTCDateTime)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    """`/新對話` 或閒置逾時後寫入；NULL 表示進行中。"""


class ConversationMessage(Base):
    """對話中的一則問答。跨回合只保存使用者問題與最終回答，不保存工具呼叫與結果。"""

    __tablename__ = "conversation_messages"
    __table_args__ = (Index("ix_conversation_messages_conversation", "conversation_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(Text)
    """`user` 或 `assistant`。"""
    content: Mapped[str] = mapped_column(CompressedText)
    reasoning: Mapped[str | None] = mapped_column(CompressedText)
    """assistant 的思考內容：DeepSeek 帶工具時要求送回（05 §7）。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class UsageEvent(Base):
    """每次呼叫模型一筆（05 §4）。試用期用來算總量；正式計費時再填 `points`。"""

    __tablename__ = "usage_events"
    __table_args__ = (
        Index("ix_usage_events_user_created", "user_id", "created_at"),
        Index("ix_usage_events_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    guild_id: Mapped[int | None] = mapped_column(BigInteger)
    session_id: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text)
    """`chat`；之後審查用 `moderation`（02 §5）。"""
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    cached_tokens: Mapped[int] = mapped_column(Integer)
    reasoning_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[float] = mapped_column(Float)
    points: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class AgentSession(Base):
    """等待使用者回答 `ask_user` 的 Session（07 §6.1）。

    P1 只存「等待回答」的 Session：主迴圈停下來時寫入，回答、取消或過期後刪除。
    `state` 是 Agent 自己的格式（JSON），storage 不解析。
    """

    __tablename__ = "sessions"
    __table_args__ = (Index("ix_sessions_expires", "expires_at"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    """呼叫端產生的 session_id。"""
    user_id: Mapped[int] = mapped_column(BigInteger)
    guild_id: Mapped[int | None] = mapped_column(BigInteger)
    place_id: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(Text)
    """P1 只有 `waiting`。"""
    state: Mapped[str] = mapped_column(CompressedText)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
