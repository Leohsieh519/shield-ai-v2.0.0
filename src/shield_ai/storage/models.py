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
    false,
    text,
    true,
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


FTS_TABLE_PREFIXES = ("memories_fts", "episodes_fts")
"""FTS5 虛擬表 `memories_fts`、`episodes_fts` 和 SQLite 自動建立的影子表（`memories_fts_data`…）。

它們用 raw SQL 建立（migration 0006、0014），不在 ORM 裡；比對 ORM 與 DB 時要排除。
"""


def include_name(name: str | None, type_: str, _parent_names: object) -> bool:
    """Alembic 的 `include_name`：比對 ORM 與 DB 時略過 FTS5 的資料表。"""
    return not (type_ == "table" and name is not None and name.startswith(FTS_TABLE_PREFIXES))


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
    summary: Mapped[str | None] = mapped_column(CompressedText)
    """超出滑動視窗的舊輪次摘要（#259）；模型寫的，送進模型時標成不可信內容。"""
    summary_upto: Mapped[int | None] = mapped_column(Integer)
    """摘要涵蓋到哪一則 `conversation_messages.id`（含）。"""
    assistant: Mapped[str | None] = mapped_column(Text)
    """和哪個自訂助理的對話（`AssistantChoice.assistant` 的格式，#724）；NULL 是一般的 bot。"""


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


class ConversationAttachment(Base):
    """附件抽出的文字，跟著對話保存（12 §3.1，#126）。原始檔案不存，只存讀得到文字的附件。"""

    __tablename__ = "conversation_attachments"
    __table_args__ = (UniqueConstraint("conversation_id", "seq"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"))
    message_id: Mapped[int] = mapped_column(
        ForeignKey("conversation_messages.id", ondelete="CASCADE")
    )
    """帶來這個附件的那一則 `user` 訊息。"""
    seq: Mapped[int] = mapped_column(Integer)
    """「附件 N」的 N：整段對話連續編號，之後的回合也對得到同一個檔案。"""
    name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    """`text` 或 `pdf`。"""
    label: Mapped[str | None] = mapped_column(Text)
    media_type: Mapped[str | None] = mapped_column(Text)
    size: Mapped[int] = mapped_column(Integer)
    """原始檔案的位元組數（只顯示用）。"""
    chars: Mapped[int] = mapped_column(Integer)
    """`text` 的字數：`text` 壓縮過，SQL 算不出長度，每位使用者的總量上限要用。"""
    note: Mapped[str | None] = mapped_column(Text)
    pages: Mapped[list[int] | None] = mapped_column(JSON)
    """PDF 每頁、每張投影片、每個工作表在 `text` 裡的開始位置。"""
    text: Mapped[str | None] = mapped_column(CompressedText)
    """NULL = 超過保存上限被清掉（列保留，讀取時請使用者重新上傳）。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class UsageEvent(Base):
    """每次呼叫模型一筆（05 §4）。試用期用來算總量；正式計費時另外填 `points`。"""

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
    """正式計費扣的點數，單位 0.1 點；試用期是 NULL。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class AgentSession(Base):
    """進行中的 Session（07 §4.2、§6.1，#255）：執行中、等待回答、暫停。

    每一步結束時寫入；結束（完成、失敗、停止）或過期後刪除，不保留歷史（#253）。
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
    """`running`、`waiting_answer` 或 `paused`（bot 重啟時 `running` 改成 `paused`）。"""
    state: Mapped[str] = mapped_column(CompressedText)
    card_channel_id: Mapped[int | None] = mapped_column(BigInteger)
    card_message_id: Mapped[int | None] = mapped_column(BigInteger)
    """卡片在哪則訊息：重啟後改成暫停時要編輯它。寫在 interaction 回覆上的卡片不記。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)


class AnswerSources(Base):
    """回答讀過的全部網址（#660）；保存期限和對話相同，無痕與「不保存」的使用者不存。"""

    __tablename__ = "answer_sources"

    session_id: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    urls: Mapped[list[str]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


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
    """Developer 在 `/admin` 貼上的金鑰，用 `MASTER_KEY` 加密（`storage.types.seal`，#104）。"""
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
    """`chat`、`moderation`、`judgment` 或 `image`（生圖，#125）。"""
    capabilities_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    price_in: Mapped[float] = mapped_column(Float, default=0.0)
    """USD / 每百萬 token；尖峰 / 離峰依供應商的 `price_schedule`。"""
    price_out: Mapped[float] = mapped_column(Float, default=0.0)
    price_cache_hit: Mapped[float] = mapped_column(Float, default=0.0)
    multiplier: Mapped[float] = mapped_column(Float, default=1.0)
    """正式計費的點數倍率（05 §4 模式 B）。"""
    min_tier: Mapped[str | None] = mapped_column(Text)
    """可以使用的最低等級 `tiers.id`（05 §4 模式 B）；NULL 是不限。"""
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


# ── Phase 2：存取與控制（02 §2–§3、#118） ──


class User(Base):
    """有指派角色的使用者。Developer 由 `OWNER_IDS` 決定，不存在這裡（02 §1）。"""

    __tablename__ = "users"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    role: Mapped[str] = mapped_column(Text)
    """`user` 或 `developer`。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class RuntimeSetting(Base):
    """全域執行期設定：緊急停止、維護模式、內測模式、計費模式……（02 §2、§3.1）。"""

    __tablename__ = "runtime_settings"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
    updated_by: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Flag(Base):
    """分層功能旗標與工具開關（02 §2、§3.3）。

    `scope` 是 `global`、`guild`、`channel` 或 `user`；`global` 時 `scope_id` 固定為 0。
    沒有資料列就用 `config/default.yaml` 的預設值。
    """

    __tablename__ = "flags"

    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    scope_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean)
    updated_by: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Quota(Base):
    """配額覆寫；預設值在 `config/default.yaml`（02 §3.4）。`scope` 同 `Flag`。"""

    __tablename__ = "quotas"

    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    scope_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[float] = mapped_column(Float)


class Tier(Base):
    """正式計費的等級（05 §4 模式 B、#318）。有等級時一定剛好有一個預設（`TierRepo` 保證）。"""

    __tablename__ = "tiers"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    """`models.min_tier` 存的就是這個。"""
    name: Mapped[str] = mapped_column(Text)
    rank: Mapped[int] = mapped_column(Integer)
    """高低順序，越大越高；`min_tier` 用它比較。"""
    points: Mapped[int] = mapped_column(Integer)
    """每個週期的點數；0 = 不限。"""
    period: Mapped[str] = mapped_column(Text, server_default="day")
    """`day`、`week`（週一）或 `month`（1 日），台灣時間午夜重新計算。"""
    window_points: Mapped[int] = mapped_column(Integer, server_default="0")
    """短時間上限：每 `window_hours` 小時最多幾點；0 = 沒有。"""
    window_hours: Mapped[int] = mapped_column(Integer, server_default="0")
    is_default: Mapped[bool] = mapped_column(Boolean)


class PointWindow(Base):
    """每個人目前的短時間視窗從什麼時候開始（05 §4、#464）；過期後下次使用時改成新的。"""

    __tablename__ = "point_windows"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)


class TierGrant(Base):
    """把等級授予使用者、Discord 角色或伺服器；同一個對象、同一個等級只有一筆。"""

    __tablename__ = "tier_grants"
    __table_args__ = (UniqueConstraint("target_type", "target_id", "tier_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    target_type: Mapped[str] = mapped_column(Text)
    """`user`、`role` 或 `guild`。"""
    target_id: Mapped[int] = mapped_column(BigInteger)
    guild_id: Mapped[int | None] = mapped_column(BigInteger)
    """`role` 所屬的伺服器；其他是 NULL。只用來記錄：角色 id 全域唯一，查詢不用比對伺服器。"""
    tier_id: Mapped[str] = mapped_column(ForeignKey("tiers.id"))
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    """NULL 是永久。"""
    created_by: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Campaign(Base):
    """試用活動（05 §4、#318）。"""

    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(Text)
    """`all`、`new_users`、`guild` 或 `role`。"""
    scope_id: Mapped[int | None] = mapped_column(BigInteger)
    """`guild`、`role` 的 id。"""
    new_user_days: Mapped[int | None] = mapped_column(Integer)
    """`new_users`：第一次使用在幾天內。"""
    benefit: Mapped[str] = mapped_column(Text)
    """`tier`、`points_bonus`、`multiplier_discount` 或 `reset_card`。"""
    tier_id: Mapped[str | None] = mapped_column(ForeignKey("tiers.id"))
    """`tier` 才有；活動結束後等級被刪除時是 NULL。"""
    amount: Mapped[int | None] = mapped_column(Integer)
    """每個週期多幾點、少扣百分之幾（1–99）或幾張重置卡。"""
    card_days: Mapped[int | None] = mapped_column(Integer)
    """重置卡領取後幾天內有效；NULL 是不會過期。"""
    starts_at: Mapped[datetime] = mapped_column(UTCDateTime)
    ends_at: Mapped[datetime] = mapped_column(UTCDateTime)
    banner_text: Mapped[str | None] = mapped_column(Text)
    """領了的人在活動期間看到的公告。"""
    max_users: Mapped[int] = mapped_column(Integer)
    """名額；0 = 不限。"""
    enabled: Mapped[bool] = mapped_column(Boolean)


class CampaignClaim(Base):
    """誰領了哪個活動，每個活動每人一筆。「刪除我的所有資料」時保留，不能靠刪除重複領。"""

    __tablename__ = "campaign_claims"

    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, index=True)
    claimed_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    """領取當時的活動結束時間。"""


class ResetCard(Base):
    """重置卡：使用者自己決定什麼時候把今天的點數歸零（05 §4、#318）。"""

    __tablename__ = "reset_cards"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("campaigns.id"))
    """哪個活動送的；Developer 直接送的是 NULL。"""
    created_by: Mapped[int | None] = mapped_column(BigInteger)
    """送卡的 Developer；活動送的是 NULL。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    """NULL 是不會過期。"""
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class UsageReset(Base):
    """重置的時間：今天的點數從最後一次重置重新計算（#318）。"""

    __tablename__ = "usage_resets"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    """NULL 是所有人。"""
    created_by: Mapped[int] = mapped_column(BigInteger)
    """Developer；用重置卡時是使用者自己。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class BetaAccess(Base):
    """內測名單（F10）。`kind` 是 `user` 或 `guild`。"""

    __tablename__ = "beta_access"

    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    target_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    added_by: Mapped[int] = mapped_column(BigInteger)
    note: Mapped[str | None] = mapped_column(Text)
    added_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Blacklist(Base):
    """黑名單（02 §3.5）。`kind` 是 `user`、`guild` 或 `channel`。"""

    __tablename__ = "blacklist"

    kind: Mapped[str] = mapped_column(Text, primary_key=True)
    target_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    reason: Mapped[str | None] = mapped_column(Text)
    until: Mapped[datetime | None] = mapped_column(UTCDateTime)
    """冷卻到什麼時候；NULL 是永久封鎖。"""
    added_by: Mapped[int] = mapped_column(BigInteger)
    added_at: Mapped[datetime] = mapped_column(UTCDateTime)


class AuditLog(Base):
    """執行期設定的每一次變更：誰、何時、舊值、新值、原因（02 §2）。"""

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_at", "at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    actor_id: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(Text)
    target: Mapped[str] = mapped_column(Text)
    old: Mapped[Any] = mapped_column(JSON, nullable=True)
    new: Mapped[Any] = mapped_column(JSON, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(UTCDateTime)


# ── Phase 2：設定（10 §3、§9、11 §1） ──


class GuildSettings(Base):
    """`/伺服器設定`：自訂前綴、@回覆頻道與 @ 提示開關（D3、D10、D17）、核准者、伺服器人設。"""

    __tablename__ = "guild_settings"

    guild_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    prefixes: Mapped[list[str]] = mapped_column(JSON, default=list)
    """自訂前綴；空的就用預設的 `&`（D9）。"""
    reply_channels: Mapped[list[int]] = mapped_column(JSON, default=list)
    """可以 @bot 回應的頻道 ID（D3）。"""
    mention_hint: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    """沒開放的頻道 @bot 時是否顯示 D17 提示。"""
    approver: Mapped[str] = mapped_column(Text, default="self", server_default=text("'self'"))
    """誰能按核准卡：`self`（觸發者本人）、`role`（有 `approver_role_id` 的人）、
    `developer`（Owner / Developer）。私訊與沒有伺服器設定時一律 `self`（#279）。"""
    approver_role_id: Mapped[int | None] = mapped_column(BigInteger)
    """`approver = role` 時的 Discord 角色。"""
    persona_name: Mapped[str | None] = mapped_column(Text)
    persona: Mapped[str | None] = mapped_column(Text)
    """伺服器人設的名字與內容，兩個一起設定；NULL = 沒有（migration 0030，#734）。"""
    updated_by: Mapped[int] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class UserProfile(Base):
    """`/設定` 的個人化設定（10 §3、§9）。欄位是 NULL 表示沒設定，用預設值。"""

    __tablename__ = "user_profiles"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    display_name: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(Text)
    timezone: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(Text)
    tone: Mapped[str | None] = mapped_column(Text)
    length: Mapped[str | None] = mapped_column(Text)
    warmth: Mapped[bool | None] = mapped_column(Boolean)
    """親切度等程度：False = 少、NULL = 預設、True = 多（`memory.profile.DEGREES`，#597）。"""
    enthusiasm: Mapped[bool | None] = mapped_column(Boolean)
    formatting: Mapped[bool | None] = mapped_column(Boolean)
    emoji: Mapped[bool | None] = mapped_column(Boolean)
    cite_sources: Mapped[bool | None] = mapped_column(Boolean)
    custom_about: Mapped[str | None] = mapped_column(Text)
    custom_style: Mapped[str | None] = mapped_column(Text)
    memory_enabled: Mapped[bool | None] = mapped_column(Boolean)
    auto_learn: Mapped[bool | None] = mapped_column(Boolean)
    use_in_public: Mapped[bool | None] = mapped_column(Boolean)
    reasoning_effort: Mapped[str | None] = mapped_column(Text)
    """`off`、`low`、`medium` 或 `high`；NULL = high（#115）。"""
    notify_mode: Mapped[str | None] = mapped_column(Text)
    """長任務完成時：`card`（預設）、`mention` 或 `dm`。"""
    allow_dm: Mapped[bool | None] = mapped_column(Boolean)
    quiet_hours: Mapped[str | None] = mapped_column(Text)
    """監看的勿擾時段，例如 `22-7`（`memory.profile.QUIET_HOURS`）；NULL = 沒有（#586）。"""
    retention_days: Mapped[int | None] = mapped_column(Integer)
    """對話保留天數：7、30（預設）或 0（不保存）；不能超過系統上限。"""
    incognito_default: Mapped[bool | None] = mapped_column(Boolean)
    allow_quote: Mapped[bool | None] = mapped_column(Boolean)
    """別人回覆我的訊息時可以帶入（預設開，D16）。"""
    billing_notice: Mapped[datetime | None] = mapped_column(UTCDateTime)
    """上次說明計費狀態的時間（#318），不是使用者的設定；NULL = 這次正式計費還沒說明過。"""
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class UserGuildProfile(Base):
    """只套用在某個伺服器的稱呼與回答風格（D21）；NULL 的欄位沿用 `user_profiles`。"""

    __tablename__ = "user_guild_profiles"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    guild_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    display_name: Mapped[str | None] = mapped_column(Text)
    tone: Mapped[str | None] = mapped_column(Text)
    length: Mapped[str | None] = mapped_column(Text)
    warmth: Mapped[bool | None] = mapped_column(Boolean)
    """親切度等程度：False = 少、NULL = 預設、True = 多（`memory.profile.DEGREES`，#597）。"""
    enthusiasm: Mapped[bool | None] = mapped_column(Boolean)
    formatting: Mapped[bool | None] = mapped_column(Boolean)
    emoji: Mapped[bool | None] = mapped_column(Boolean)
    cite_sources: Mapped[bool | None] = mapped_column(Boolean)
    custom_style: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


# ── Phase 2：記憶（10 §9、F6） ──


class Memory(Base):
    """一條記憶。`content` 由 trigger 同步到 FTS5 的 `memories_fts`（migration 0006）。

    `content` 不能用 `CompressedText`：FTS5 要索引原文。
    """

    __tablename__ = "memories"
    __table_args__ = (Index("ix_memories_owner", "owner_type", "owner_id", "status"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_type: Mapped[str] = mapped_column(Text)
    """`user`、`guild`、`channel` 或 `assistant`。"""
    owner_id: Mapped[int] = mapped_column(BigInteger)
    category: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    visibility: Mapped[str] = mapped_column(Text)
    """`anywhere` 或 `dm_only`（10 §6.1）。"""
    source: Mapped[str] = mapped_column(Text)
    """`explicit`、`extracted` 或 `settings`。"""
    confidence: Mapped[float] = mapped_column(Float)
    importance: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(Text)
    """`active`、`pending`、`superseded` 或 `archived`。"""
    supersedes_id: Mapped[int | None] = mapped_column(
        ForeignKey("memories.id", ondelete="SET NULL")
    )
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    use_count: Mapped[int] = mapped_column(Integer, default=0)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    pinned: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    """本人在 `/記憶` 釘選：每次回答都帶入（migration 0029，#734）。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Episode(Base):
    """回顧記憶：一次有計畫或產出檔案的任務的摘要（10 §2、§9，#281）。

    `title`、`summary` 由 trigger 同步到 FTS5 的 `episodes_fts`（migration 0014），不能壓縮。
    摘要可能轉述了任務讀過的外部內容（網頁、附件），讀出來給模型時要當成不可信內容。
    """

    __tablename__ = "episodes"
    __table_args__ = (Index("ix_episodes_user", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    session_id: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text)
    artifacts_json: Mapped[list[str]] = mapped_column(JSON)
    """產出的檔名（檔案本身不在主機保存，09 §2）。"""
    visibility: Mapped[str] = mapped_column(Text)
    """`anywhere` 或 `dm_only`：和 bot 私訊裡做的任務只在私訊查得到（10 §6.1）。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class MemoryEvent(Base):
    """記憶的變動紀錄，給 `/admin` 的記憶指標用（10 §8.1），不含內容。

    `memory_id` 不設外鍵：記憶刪除後，`delete` 事件仍要留著。
    """

    __tablename__ = "memory_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    memory_id: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(Text)
    """`create`、`update`、`delete`、`use`、`reject`、`confirm` 或 `dismiss`（#221）。"""
    actor: Mapped[str] = mapped_column(Text)
    """`user`（本人操作）或 `system`（自動擷取、到期等）。"""
    at: Mapped[datetime] = mapped_column(UTCDateTime)


# ── Phase 3：使用者自建的 Skill（06 §3.4、#322） ──


class UserSkill(Base):
    """使用者自己建立的 Skill，只有本人看得到。內建 Skill 從檔案載入，不在這裡。"""

    __tablename__ = "skills"
    __table_args__ = (UniqueConstraint("owner_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class SkillShare(Base):
    """分享到伺服器的 Skill：送審時的內容副本與審核狀態（#322）。"""

    __tablename__ = "skill_shares"
    __table_args__ = (
        Index("ix_skill_shares_guild_status", "guild_id", "status"),
        # 編號不重複使用：管理員畫面上舊的「核准」按鈕，不會對到重新送審的新內容
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    skill_id: Mapped[int] = mapped_column(ForeignKey("skills.id", ondelete="CASCADE"))
    guild_id: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(Text)
    """`pending`、`approved` 或 `rejected`（沒有核准，或核准後被下架）。"""
    name: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text)
    requested_at: Mapped[datetime] = mapped_column(UTCDateTime)
    decided_by: Mapped[int | None] = mapped_column(BigInteger)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


# ── Phase 2：審查（02 §4.4、#138） ──


class ModerationEvent(Base):
    """審查擋下 / 警告的事件。事件本身永久保留；原文片段 30 天後清空（#138）。"""

    __tablename__ = "moderation_events"
    __table_args__ = (
        Index("ix_moderation_events_status_created", "status", "created_at"),
        Index("ix_moderation_events_user_created", "user_id", "created_at"),
        Index("ix_moderation_events_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger)
    guild_id: Mapped[int | None] = mapped_column(BigInteger)
    channel_id: Mapped[int] = mapped_column(BigInteger)
    """討論串裡是 thread id（同 `place_id`）。"""
    session_id: Mapped[str | None] = mapped_column(Text)
    target: Mapped[str] = mapped_column(Text)
    """`input`、`response` 或 `image_prompt`。"""
    verdict: Mapped[str] = mapped_column(Text)
    """`block` 或 `warn`。"""
    categories: Mapped[list[str]] = mapped_column(JSON)
    provider: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(Text)
    """HMAC-SHA256 hex（金鑰由 `MASTER_KEY` 用 HKDF 衍生）；純 SHA-256 的短句猜得出原文。"""
    excerpt: Mapped[bytes | None] = mapped_column(LargeBinary)
    """加密片段（`storage.types.seal`，和 `EncryptedCompressed` 同一種格式）。只有 `block` 才存。"""
    status: Mapped[str] = mapped_column(Text)
    """`pending`、`logged`、`false_positive` 或 `confirmed`。"""
    resolved_by: Mapped[int | None] = mapped_column(BigInteger)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


# ── Phase 4：主動型功能（01 §5.10、#586） ──


class ScheduledTaskRow(Base):
    """時間到自動執行的任務；一次性的做完就刪掉。"""

    __tablename__ = "scheduled_tasks"
    __table_args__ = (
        Index("ix_scheduled_tasks_status_next", "status", "next_run_at"),
        # 編號不重複使用：舊面板上的按鈕不會對到新的任務
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    kind: Mapped[str] = mapped_column(Text)
    """`remind`（提醒）、`run`（排程）或 `watch`（監看）。"""
    prompt: Mapped[str] = mapped_column(Text)
    rule_json: Mapped[dict[str, Any]] = mapped_column(JSON)
    """`scheduler.Rule`：日期、時間、星期幾。"""
    timezone: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    """`active` 或 `paused`。"""
    pause_reason: Mapped[str | None] = mapped_column(Text)
    failures: Mapped[int] = mapped_column(Integer)
    """連續失敗幾次；成功就歸零。"""
    next_run_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    """NULL 是一次性的任務正在做。"""
    last_run_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    renew_by: Mapped[datetime | None] = mapped_column(UTCDateTime)
    """這之前沒有續期就暫停；NULL 是不用續（提醒、一次性的排程）。"""
    renew_asked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    """這一期問過要不要續的時間；沒問過的不會因為到期而暫停。"""
    source_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    """監看的來源（`scheduler.source.Source`）；其他種類是 NULL。"""
    seen_text: Mapped[str | None] = mapped_column(Text)
    """監看上次讀到的內容，用來比對有沒有變。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


# ── 自訂助理（01 §5.11、#724） ──


class Assistant(Base):
    """使用者自己建立的助理，只有本人看得到、用得到。"""

    __tablename__ = "assistants"
    __table_args__ = (
        UniqueConstraint("owner_id", "name"),
        # 編號不重複使用：刪除後新建的助理，不會接到舊助理的對話
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str] = mapped_column(Text)
    icon: Mapped[str] = mapped_column(Text)
    persona: Mapped[str] = mapped_column(Text)
    """個性與專長：使用者寫的，放進提示詞時和自訂提示詞同一個等級，不擴權。"""
    model_id: Mapped[int | None] = mapped_column(ForeignKey("models.id"))
    """NULL 是用使用者平常的模型。"""
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class AssistantChoice(Base):
    """「在這裡都用它」：使用者在一個地方固定用哪個助理；沒有這一列就是一般的 bot。"""

    __tablename__ = "assistant_choices"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    place_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    """和 `Conversation.place_id` 相同。"""
    assistant: Mapped[str] = mapped_column(Text)
    """`user.<assistants.id>`；內建的是 `builtin.<代號>`。"""
