"""`/設定` →「🔒 隱私」：匯出 / 刪除我的所有資料（10 §3，#135）。

「我的資料」= 使用者本人的記憶（含回顧，#281）、對話（含附件文字）、回答的來源（#660）、
等待回答的 Session、設定、選的模型、自己關掉的功能、自己建立的 Skill，以及分享到
伺服器的副本（#322）、自訂助理（#724）、提醒等自動執行的任務（#586）。
下列是營運紀錄，不算使用者資料，**不刪也不匯出**：用量（`usage_events`，計費與配額）、
等級授予、活動領取與重置（`tier_grants`、`campaign_claims`、`reset_cards`、`usage_resets`、`point_windows`，#318、#464）、稽核日誌、黑名單與內測名單、角色、配額覆寫。
審查事件（`moderation_events`，濫用處理）的事件保留，但**原文片段刪除**；匯出只有中繼資料
（時間、對象、分類、狀態，#138、02 §4.1）。瀏覽器 profile、鑰匙圈、連接器授權還沒有實作（P3 之後），
有了再加進 `delete`。
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.memory.episodes import EpisodeWriter
from shield_ai.memory.extract import AutoLearner
from shield_ai.storage.models import (
    AgentSession,
    AnswerSources,
    Assistant,
    AssistantChoice,
    Conversation,
    ConversationAttachment,
    ConversationMessage,
    Episode,
    Flag,
    Memory,
    MemoryEvent,
    ScheduledTaskRow,
    SkillShare,
    UserGuildProfile,
    UserModelPref,
    UserProfile,
    UserSkill,
)
from shield_ai.storage.moderation import ModerationRepo

USER = "user"

DELETED_TABLES = frozenset(
    {
        "conversations",
        "conversation_messages",
        "conversation_attachments",
        "memories",
        "memory_events",
        "episodes",
        "sessions",
        "answer_sources",
        "user_profiles",
        "user_guild_profiles",
        "user_model_prefs",
        "flags",
        "skills",
        "skill_shares",
        "scheduled_tasks",
        "assistants",
        "assistant_choices",
    }
)
"""`delete` 會刪的資料表（只刪這位使用者的列）。"""
KEPT_TABLES = frozenset(
    {
        "usage_events",
        "moderation_events",
        "audit_log",
        "blacklist",
        "beta_access",
        "users",
        "quotas",
        "tier_grants",
        "campaign_claims",
        "reset_cards",
        "usage_resets",
        "point_windows",
    }
)
"""有使用者 id、但屬於營運紀錄而不刪的資料表。新增有使用者 id 的資料表時，要放進其中一邊。

`moderation_events` 的事件保留、原文片段清掉（`ModerationRepo.forget_user`，#138）。
"""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _row(row: Any, *names: str) -> dict[str, Any]:
    return {n: _iso(v) if isinstance(v := getattr(row, n), datetime) else v for n in names}


class UserData:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        moderation: ModerationRepo,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        episodes: EpisodeWriter | None = None,
        learner: AutoLearner | None = None,
    ) -> None:
        """`episodes`、`learner` 有值時，刪除前先等這位使用者背景寫入中的回顧（#281）
        與自動記憶（#332）寫完。"""
        self._sessions = sessions
        self._moderation = moderation
        self._clock = clock
        self._episodes = episodes
        self._learner = learner

    async def export(self, user_id: int) -> dict[str, Any]:
        """可以直接 `json.dumps` 的字典。"""
        async with self._sessions() as session:

            async def rows(query: Select[Any]) -> list[Any]:
                return list((await session.scalars(query)).all())

            profile = await session.get(UserProfile, user_id)
            guilds = await rows(select(UserGuildProfile).where(UserGuildProfile.user_id == user_id))
            prefs = await rows(select(UserModelPref).where(UserModelPref.user_id == user_id))
            flags = await rows(select(Flag).where(Flag.scope == USER, Flag.scope_id == user_id))
            memories = await rows(
                select(Memory)
                .where(Memory.owner_type == USER, Memory.owner_id == user_id)
                .order_by(Memory.id)
            )
            episodes = await rows(
                select(Episode).where(Episode.user_id == user_id).order_by(Episode.id)
            )
            conversations = await rows(
                select(Conversation)
                .where(Conversation.user_id == user_id)
                .order_by(Conversation.id)
            )
            ids = [c.id for c in conversations]
            messages = await rows(
                select(ConversationMessage)
                .where(ConversationMessage.conversation_id.in_(ids))
                .order_by(ConversationMessage.id)
            )
            attachments = await rows(
                select(ConversationAttachment)
                .where(ConversationAttachment.conversation_id.in_(ids))
                .order_by(ConversationAttachment.id)
            )
            skills = await rows(
                select(UserSkill).where(UserSkill.owner_id == user_id).order_by(UserSkill.id)
            )
            shares = await rows(
                select(SkillShare)
                .where(SkillShare.skill_id.in_([s.id for s in skills]))
                .order_by(SkillShare.id)
            )
            tasks = await rows(
                select(ScheduledTaskRow)
                .where(ScheduledTaskRow.user_id == user_id)
                .order_by(ScheduledTaskRow.id)
            )
            assistants = await rows(
                select(Assistant).where(Assistant.owner_id == user_id).order_by(Assistant.id)
            )
            sources = await rows(
                select(AnswerSources)
                .where(AnswerSources.user_id == user_id)
                .order_by(AnswerSources.created_at)
            )
        moderation = await self._moderation.export_user(user_id)
        profile_fields = [c.name for c in UserProfile.__table__.columns if c.name != "user_id"]
        guild_fields = [
            c.name for c in UserGuildProfile.__table__.columns if c.name not in ("user_id",)
        ]
        return {
            "user_id": str(user_id),
            "exported_at": self._clock().isoformat(),
            "settings": _row(profile, *profile_fields) if profile is not None else None,
            "server_settings": [_row(g, *guild_fields) for g in guilds],
            "model_preferences": [_row(p, "scope_type", "scope_id", "model_id") for p in prefs],
            "disabled_features": [f.key for f in flags if not f.enabled],
            "skills": [
                {
                    **_row(s, "name", "description", "body", "created_at", "updated_at"),
                    "shares": [
                        _row(x, "guild_id", "status", "name", "description", "body", "requested_at")
                        for x in shares
                        if x.skill_id == s.id
                    ],
                }
                for s in skills
            ],
            "assistants": [
                _row(a, "name", "icon", "persona", "model_id", "created_at", "updated_at")
                for a in assistants
            ],
            "memories": [
                _row(
                    m,
                    "id",
                    "category",
                    "content",
                    "visibility",
                    "source",
                    "status",
                    "pinned",
                    "expires_at",
                    "created_at",
                )
                for m in memories
            ],
            "episodes": [
                _row(e, "id", "title", "summary", "artifacts_json", "visibility", "created_at")
                for e in episodes
            ],
            "conversations": [
                {
                    **_row(c, "id", "place_id", "guild_id", "created_at", "ended_at", "summary"),
                    "assistant": c.assistant,
                    "messages": [
                        _row(m, "role", "content", "created_at")
                        for m in messages
                        if m.conversation_id == c.id
                    ],
                    "attachments": [
                        _row(a, "seq", "name", "kind", "text", "created_at")
                        for a in attachments
                        if a.conversation_id == c.id
                    ],
                }
                for c in conversations
            ],
            "scheduled_tasks": [
                _row(
                    t,
                    "kind",
                    "prompt",
                    "rule_json",
                    "source_json",
                    "timezone",
                    "status",
                    "pause_reason",
                    "next_run_at",
                    "last_run_at",
                    "renew_by",
                    "created_at",
                )
                for t in tasks
            ],
            "answer_sources": [_row(s, "urls", "created_at") for s in sources],
            "moderation_events": moderation,
        }

    async def delete(self, user_id: int) -> dict[str, int]:
        """刪掉這位使用者的所有資料（一個交易）；回傳每張表刪了幾列。"""
        counts: dict[str, int] = {}
        if self._episodes is not None:
            await self._episodes.settle(user_id)
        if self._learner is not None:
            await self._learner.settle(user_id)
        async with self._sessions.begin() as session:

            async def run(name: str, statement: Any) -> None:
                result = await session.execute(statement)
                counts[name] = int(getattr(result, "rowcount", 0) or 0)

            conversations = select(Conversation.id).where(Conversation.user_id == user_id)
            memories = select(Memory.id).where(
                Memory.owner_type == USER, Memory.owner_id == user_id
            )
            # 子表先刪：不依賴 SQLite 的 foreign_keys PRAGMA
            await run(
                "conversation_attachments",
                delete(ConversationAttachment).where(
                    ConversationAttachment.conversation_id.in_(conversations)
                ),
            )
            await run(
                "conversation_messages",
                delete(ConversationMessage).where(
                    ConversationMessage.conversation_id.in_(conversations)
                ),
            )
            await run("conversations", delete(Conversation).where(Conversation.user_id == user_id))
            await run(
                "memory_events", delete(MemoryEvent).where(MemoryEvent.memory_id.in_(memories))
            )
            await run(
                "memories",
                delete(Memory).where(Memory.owner_type == USER, Memory.owner_id == user_id),
            )
            await run("episodes", delete(Episode).where(Episode.user_id == user_id))
            await run("sessions", delete(AgentSession).where(AgentSession.user_id == user_id))
            await run(
                "answer_sources", delete(AnswerSources).where(AnswerSources.user_id == user_id)
            )
            await run("user_profiles", delete(UserProfile).where(UserProfile.user_id == user_id))
            await run(
                "user_guild_profiles",
                delete(UserGuildProfile).where(UserGuildProfile.user_id == user_id),
            )
            await run(
                "user_model_prefs", delete(UserModelPref).where(UserModelPref.user_id == user_id)
            )
            await run("flags", delete(Flag).where(Flag.scope == USER, Flag.scope_id == user_id))
            skills = select(UserSkill.id).where(UserSkill.owner_id == user_id)
            await run("skill_shares", delete(SkillShare).where(SkillShare.skill_id.in_(skills)))
            await run("skills", delete(UserSkill).where(UserSkill.owner_id == user_id))
            await run("assistants", delete(Assistant).where(Assistant.owner_id == user_id))
            await run(
                "assistant_choices",
                delete(AssistantChoice).where(AssistantChoice.user_id == user_id),
            )
            await run(
                "scheduled_tasks",
                delete(ScheduledTaskRow).where(ScheduledTaskRow.user_id == user_id),
            )
        if self._learner is not None:
            self._learner.forget_user(user_id)
        # 審查事件保留，只清原文片段（#138）
        counts["moderation_excerpts"] = await self._moderation.forget_user(user_id)
        return counts
