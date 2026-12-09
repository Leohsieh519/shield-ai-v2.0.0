"""ORM 資料表。各 Phase 的 Issue 在這裡加資料表，再寫對應的 migration。"""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Text,
    UniqueConstraint,
)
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


class Provider(Base):
    """模型供應商：一個 API 端點 + 一組金鑰（05 §2、§8）。"""

    __tablename__ = "providers"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    adapter: Mapped[str] = mapped_column(Text)
    """適配器名稱，P1 只有 `openai_chat`。"""
    base_url: Mapped[str] = mapped_column(Text)
    key_ref: Mapped[str | None] = mapped_column(Text)
    """放金鑰的**環境變數名稱**（例如 `DEEPSEEK_API_KEYS`）；金鑰本身不進 DB（05 §2）。"""
    key_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    """Owner 在 `/admin` 貼上的金鑰，用 `MASTER_KEY` 加密（`storage.types.seal`，#104）。"""
    rpm: Mapped[int | None] = mapped_column(Integer)
    tpm: Mapped[int | None] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    extra_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    """適配器專屬設定，例如 `price_schedule: flat | deepseek`（尖峰 / 離峰計價，#65）。"""


class Model(Base):
    """某個供應商上的一個模型，加上能力、價格、倍率（05 §8）。"""

    __tablename__ = "models"
    __table_args__ = (UniqueConstraint("provider_id", "model_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider_id: Mapped[int] = mapped_column(ForeignKey("providers.id"))
    model_id: Mapped[str] = mapped_column(Text)
    """供應商那邊的模型 ID（送進 API 的字串）。"""
    alias: Mapped[str | None] = mapped_column(Text)
    display_name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    """`chat`、`moderation` 或 `judgment`。"""
    capabilities_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    price_in: Mapped[float] = mapped_column(Float, default=0.0)
    """USD / 每百萬 token；尖峰 / 離峰依供應商的 `price_schedule`。"""
    price_out: Mapped[float] = mapped_column(Float, default=0.0)
    price_cache_hit: Mapped[float] = mapped_column(Float, default=0.0)
    multiplier: Mapped[float] = mapped_column(Float, default=1.0)
    """正式計費的點數倍率（05 §4 模式 B）；P1 不使用。"""
    min_tier: Mapped[str | None] = mapped_column(Text)
    """可以使用的最低等級（05 §4 模式 B）；P1 不使用。"""
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)


class ModelRole(Base):
    """角色（`default`、`moderation`…）的主要模型與備援順序（05 §5、§8）。

    `scope_type` 是 `global` 時 `scope_id` 固定為 0；伺服器 / 頻道層級是 P2。
    """

    __tablename__ = "model_roles"

    role: Mapped[str] = mapped_column(Text, primary_key=True)
    scope_type: Mapped[str] = mapped_column(Text, primary_key=True)
    scope_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    model_id: Mapped[int] = mapped_column(ForeignKey("models.id"))
    fallback_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    """備援模型的 `models.id`，依序嘗試。"""


class UserModelPref(Base):
    """使用者選的模型（`/模型`）。P1 只有 `scope_type=global`、`scope_id=0`。"""

    __tablename__ = "user_model_prefs"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    scope_type: Mapped[str] = mapped_column(Text, primary_key=True)
    scope_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    model_id: Mapped[int] = mapped_column(ForeignKey("models.id"))
