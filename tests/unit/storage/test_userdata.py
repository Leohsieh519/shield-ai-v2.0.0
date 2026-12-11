"""🔒 隱私：匯出 / 刪除我的所有資料、對話保留天數（10 §3、#135 驗收條件 1）。"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.app.runner import prune_conversations
from shield_ai.memory.profile import ProfileStore
from shield_ai.storage.models import (
    AgentSession,
    Base,
    Conversation,
    ConversationAttachment,
    ConversationMessage,
    Flag,
    Memory,
    Model,
    Provider,
    UserGuildProfile,
    UserModelPref,
    UserProfile,
)
from shield_ai.storage.userdata import DELETED, KEPT, UserDataRepo

NOW = datetime(2026, 12, 11, tzinfo=UTC)


async def seed(
    sessions: async_sessionmaker[AsyncSession], user_id: int, *, age_days: int = 0
) -> None:
    at = NOW - timedelta(days=age_days)
    async with sessions.begin() as s:
        if await s.get(Provider, 1) is None:
            s.add(Provider(id=1, name="p", adapter="openai_chat", base_url="https://x"))
            await s.flush()
            s.add(Model(id=1, provider_id=1, model_id="m", display_name="M", kind="chat"))
        s.add_all(
            [
                UserProfile(user_id=user_id, display_name="小明", updated_at=at),
                UserGuildProfile(user_id=user_id, guild_id=9, tone="casual", updated_at=at),
                Memory(
                    owner_type="user", owner_id=user_id, category="fact",
                    content=f"秘密記憶{user_id}號", visibility="anywhere", source="explicit",
                    confidence=1.0, importance=0.5, status="active", created_at=at,
                ),
                AgentSession(
                    id=f"s{user_id}", user_id=user_id, place_id=2, status="waiting",
                    state="{}", created_at=at, expires_at=at,
                ),
                UserModelPref(user_id=user_id, scope_type="global", scope_id=0, model_id=1),
                Flag(scope="user", scope_id=user_id, key="tool.web_search", enabled=False,
                     updated_by=user_id, updated_at=at),
            ]
        )  # fmt: skip
        conv = Conversation(user_id=user_id, place_id=2, created_at=at, last_active_at=at)
        s.add(conv)
        await s.flush()
        msg = ConversationMessage(
            conversation_id=conv.id, role="user", content="問題", created_at=at
        )
        s.add(msg)
        await s.flush()
        s.add(
            ConversationAttachment(
                conversation_id=conv.id, message_id=msg.id, seq=1, name="a.txt", kind="text",
                size=1, chars=1, text="附件", created_at=at,
            )
        )  # fmt: skip


async def count(sessions: async_sessionmaker[AsyncSession], model: type[Base]) -> int:
    async with sessions() as s:
        return int((await s.execute(select(func.count()).select_from(model))).scalar_one())


def test_every_user_table_is_deleted_or_kept_on_purpose() -> None:
    # 新增有 user_id 的資料表時，要決定「刪除我的所有資料」要不要刪它
    with_user = {t.name for t in Base.metadata.tables.values() if "user_id" in t.columns}
    decided = {m.__tablename__ for m in (*DELETED, *KEPT)}
    assert with_user <= decided


async def test_delete_removes_all_my_data_only(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(migrated_sessions, 1)
    await seed(migrated_sessions, 2)
    repo = UserDataRepo(migrated_sessions)
    await repo.delete(1)
    for model in (*DELETED, ConversationMessage, ConversationAttachment):
        assert await count(migrated_sessions, model) == 1, model.__tablename__
    assert all(rows == [] for rows in (await repo.export(1)).values())
    async with migrated_sessions() as s:
        found = await s.execute(text("SELECT rowid FROM memories_fts WHERE content LIKE '%1號%'"))
        assert found.all() == []  # 全文索引也跟著刪


async def test_export_has_conversations_with_messages(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await seed(migrated_sessions, 1)
    data = await UserDataRepo(migrated_sessions).export(1)
    assert data["user_profiles"][0]["display_name"] == "小明"
    assert data["memories"][0]["content"] == "秘密記憶1號"
    [conv] = data["conversations"]
    assert conv["conversation_messages"][0]["content"] == "問題"
    assert conv["conversation_attachments"][0]["text"] == "附件"


async def test_prune_respects_system_limit_and_shorter_choice(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    profiles = ProfileStore(migrated_sessions)
    await seed(migrated_sessions, 1, age_days=31)  # 預設：超過 30 天
    await seed(migrated_sessions, 2, age_days=8)  # 選 7 天
    await seed(migrated_sessions, 3, age_days=8)  # 預設 30 天：留著
    await profiles.update(2, retention_days=7)
    await profiles.update(3, retention_days=90)  # 超過上限也只留 30 天（這筆還沒到）
    repo = UserDataRepo(migrated_sessions)
    assert await prune_conversations(profiles, repo, NOW) == 2
    remaining = {u: len(d["conversations"][0]["conversation_messages"]) for u in (1, 2, 3)
                 for d in [await repo.export(u)]}  # fmt: skip
    assert remaining == {1: 0, 2: 0, 3: 1}
