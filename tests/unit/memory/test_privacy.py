"""匯出 / 刪除我的所有資料（10 §3、#135 驗收條件 1）。"""

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.agent.events import PlanItem
from shield_ai.agent.inbound import Scope
from shield_ai.control.flags import LayeredFlags
from shield_ai.memory.episodes import EpisodeStore, EpisodeWriter, Finished
from shield_ai.memory.extract import AutoLearner
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.privacy import DELETED_TABLES, KEPT_TABLES, UserData
from shield_ai.memory.profile import ProfileStore
from shield_ai.memory.store import ANYWHERE, DM_ONLY, MemoryStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.providers.base import Message
from shield_ai.storage.assistants import AssistantDraft, AssistantRepo
from shield_ai.storage.conversations import ConversationRepo, StoredAttachment, Summary
from shield_ai.storage.flags import FlagRepo
from shield_ai.storage.models import Base, ModerationEvent, UserGuildProfile
from shield_ai.storage.moderation import ModerationRepo, NewModerationEvent
from shield_ai.storage.scheduled_tasks import ScheduledTaskRepo
from shield_ai.storage.sessions import WAITING, SessionRepo
from shield_ai.storage.skill_shares import SkillShareRepo
from shield_ai.storage.skills import SkillRepo
from shield_ai.storage.sources import SourceRepo

NOW = datetime(2026, 12, 12, tzinfo=UTC)
KEY = bytes(32)
ME, OTHER = 1, 2
USER_COLUMNS = {"user_id", "owner_id", "scope_id", "target_id"}
NOT_USER_TABLES = {"model_roles", "campaigns"}
"""`scope_id` 是全域、伺服器或角色，不是使用者。"""


def user_data(sessions: async_sessionmaker[AsyncSession], **kwargs: Any) -> UserData:
    return UserData(sessions, ModerationRepo(sessions, master_key=KEY), **kwargs)


async def fill(sessions: async_sessionmaker[AsyncSession], user_id: int) -> None:
    conversations = ConversationRepo(sessions)
    await conversations.add_turn(
        None,
        user_id=user_id,
        place_id=10,
        guild_id=None,
        question=f"問題{user_id}",
        answer=f"回答{user_id}",
        reasoning=None,
        now=NOW,
        attachments=[StoredAttachment(1, "a.txt", "text", 3, f"附件{user_id}")],
    )
    active = await conversations.active(user_id, 10)
    assert active is not None
    await conversations.set_summary(active.id, Summary(f"摘要{user_id}", 1))
    store = MemoryStore(sessions)
    memory_id = await store.add(user_id, f"記憶{user_id}", category="fact", visibility=ANYWHERE)
    await store.add(user_id, f"私密{user_id}", category="fact", visibility=DM_ONLY)
    await store.delete(user_id, memory_id, visibilities=(ANYWHERE,))  # 留下 memory_events
    await store.add(user_id, f"記憶{user_id}", category="fact", visibility=ANYWHERE)
    await EpisodeStore(sessions).add(
        user_id,
        f"s{user_id}",
        title=f"回顧{user_id}",
        summary=f"做了報告{user_id}",
        artifacts=[f"報告{user_id}.md"],
        visibility=ANYWHERE,
    )
    await ProfileStore(sessions).update(user_id, display_name=f"名字{user_id}")
    async with sessions.begin() as session:
        session.add(UserGuildProfile(user_id=user_id, guild_id=7, tone="friendly", updated_at=NOW))
    await SessionRepo(sessions).save(
        f"s{user_id}",
        status=WAITING,
        user_id=user_id,
        guild_id=None,
        place_id=10,
        state="{}",
        now=NOW,
        expires_at=NOW + timedelta(hours=1),
    )
    await SourceRepo(sessions).save(f"s{user_id}", user_id, [f"https://{user_id}.tw/"], NOW)
    flags = LayeredFlags(FlagRepo(sessions), defaults={})
    await flags.set("user", user_id, "tools.web_search", False, actor_id=user_id, reason=None)
    await SkillRepo(sessions).save(
        user_id, None, name=f"技能{user_id}", description="說明", body="步驟", limit=10, now=NOW
    )
    [skill] = await SkillRepo(sessions).owned(user_id)
    assert await SkillShareRepo(sessions).request(user_id, skill.id, 7, now=NOW)
    assistants = AssistantRepo(sessions)
    draft = AssistantDraft(f"助理{user_id}", "🎓", f"個性{user_id}")
    assert await assistants.save(user_id, None, draft, limit=10, now=NOW) == "saved"
    await assistants.choose(user_id, 10, "builtin.x")
    await ScheduledTaskRepo(sessions).add(
        user_id, "remind", f"提醒{user_id}", {"time": "08:00:00"}, "Asia/Taipei", NOW, NOW
    )
    await ModerationRepo(sessions, master_key=KEY).add(
        NewModerationEvent(
            user_id=user_id,
            guild_id=None,
            channel_id=2,
            session_id="s1",
            target="input",
            verdict="block",
            categories=["hate"],
            provider="stub",
            content_hash="ab",
            excerpt=f"片段{user_id}",
            status="pending",
            created_at=NOW,
        )
    )


async def count(sessions: async_sessionmaker[AsyncSession], table: str) -> int:
    async with sessions() as session:
        return int(
            await session.scalar(select(func.count()).select_from(Base.metadata.tables[table])) or 0
        )


async def test_delete_removes_only_my_rows(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await fill(migrated_sessions, ME)
    await fill(migrated_sessions, OTHER)
    before = {t: await count(migrated_sessions, t) for t in DELETED_TABLES}

    counts = await user_data(migrated_sessions).delete(ME)
    after = {t: await count(migrated_sessions, t) for t in DELETED_TABLES}
    # user_model_prefs 要有模型才能建，這裡沒有資料；其他每張表都刪掉了「我」的列、留著別人的
    for table in DELETED_TABLES - {"user_model_prefs"}:
        assert counts[table] > 0, table
        assert after[table] == before[table] - counts[table] > 0, table
    assert counts["user_model_prefs"] == 0

    assert await ProfileStore(migrated_sessions).get(OTHER) != await ProfileStore(
        migrated_sessions
    ).get(ME)
    exported = await user_data(migrated_sessions).export(ME)
    assert exported["memories"] == [] and exported["conversations"] == []
    assert exported["episodes"] == [] and exported["skills"] == []
    assert exported["assistants"] == []
    assert exported["settings"] is None and exported["disabled_features"] == []
    # 審查事件保留，只清掉我的原文片段（#138）
    assert counts["moderation_excerpts"] == 1
    async with migrated_sessions() as session:
        events = {e.user_id: e for e in await session.scalars(select(ModerationEvent))}
    assert events[ME].excerpt is None and events[ME].categories == ["hate"]
    assert events[OTHER].excerpt is not None


def test_every_table_with_a_user_id_is_accounted_for() -> None:
    # 新增有使用者 id 的資料表時，要決定刪除我的所有資料時刪不刪
    for name, table in Base.metadata.tables.items():
        if USER_COLUMNS & set(table.columns.keys()):
            assert name in DELETED_TABLES | KEPT_TABLES | NOT_USER_TABLES, name


async def test_export_has_my_data_only(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    await fill(migrated_sessions, ME)
    await fill(migrated_sessions, OTHER)
    exported = await user_data(migrated_sessions, clock=lambda: NOW).export(ME)
    text = json.dumps(exported, ensure_ascii=False)
    assert (
        "名字2" not in text and "摘要2" not in text and "問題2" not in text and "記憶2" not in text
    )
    assert "回顧2" not in text and "技能2" not in text and "提醒2" not in text
    [task] = exported["scheduled_tasks"]  # 提醒等自動執行的任務（#586）
    assert task["prompt"] == f"提醒{ME}" and task["rule_json"] == {"time": "08:00:00"}
    [skill] = exported["skills"]  # 自建的 Skill 與分享的副本（#322）
    assert skill["name"] == "技能1"
    assert [(s["guild_id"], s["status"]) for s in skill["shares"]] == [(7, "pending")]
    [assistant] = exported["assistants"]  # 自訂助理（#724）
    assert (assistant["name"], assistant["persona"]) == ("助理1", "個性1")
    [episode] = exported["episodes"]  # 回顧記憶也是我的資料（#281）
    assert episode["title"] == "回顧1" and episode["artifacts_json"] == ["報告1.md"]
    assert exported["settings"]["display_name"] == "名字1"
    assert exported["server_settings"][0]["tone"] == "friendly"
    assert exported["disabled_features"] == ["tools.web_search"]
    assert {m["content"] for m in exported["memories"]} == {"記憶1", "私密1"}
    [conversation] = exported["conversations"]
    assert [m["content"] for m in conversation["messages"]] == ["問題1", "回答1"]
    assert conversation["summary"] == "摘要1"  # 滾動摘要也是我的資料（#262）
    assert conversation["attachments"][0]["text"] == "附件1"
    assert exported["answer_sources"] == [
        {"urls": ["https://1.tw/"], "created_at": NOW.isoformat()}
    ]
    # 審查事件只匯出中繼資料，不含片段
    assert exported["moderation_events"] == [
        {
            "created_at": NOW.isoformat(),
            "target": "input",
            "categories": ["hate"],
            "status": "pending",
        }
    ]
    assert "片段" not in text


async def test_delete_waits_for_episode_being_written(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """任務剛完成就按「刪除我的所有資料」：背景寫入的回顧不能在刪除之後才落地（#285）。"""
    release = asyncio.Event()

    async def slow(user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        await release.wait()
        return json.dumps({"title": "剛完成的任務", "summary": "摘要"})

    writer = EpisodeWriter(EpisodeStore(migrated_sessions), slow, None)
    writer.schedule(
        Finished(ME, "s", Scope(channel_id=1), "問題", "回答", (PlanItem("步驟", "done"),), ())
    )
    deleting = asyncio.create_task(user_data(migrated_sessions, episodes=writer).delete(ME))
    await asyncio.sleep(0)
    assert not deleting.done()
    release.set()
    counts = await deleting
    assert counts["episodes"] == 1 and await count(migrated_sessions, "episodes") == 0


async def test_delete_waits_for_memories_being_learned(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """問完就按「刪除我的所有資料」：背景擷取的記憶不能在刪除之後才落地（#332）。"""
    release = asyncio.Event()

    async def slow(user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        await release.wait()
        memory = {
            "content": "在學 Rust",
            "category": "fact",
            "kind": "direct",
            "sensitive": False,
            "about_user": True,
        }
        return json.dumps({"memories": [memory]})

    writes = TurnWrites()
    learner = AutoLearner(
        MemoryStore(migrated_sessions), slow, incognito=Incognito(), writes=writes
    )
    writes.begin("s")
    learner.schedule("s", ME, Scope(channel_id=1), "我在學 Rust", "加油")
    learner.schedule("s", OTHER, Scope(channel_id=1), "我在學 Rust", "加油")
    data = user_data(migrated_sessions, learner=learner)
    # 別人的擷取不用等：沒有在背景擷取的使用者馬上刪完
    await asyncio.wait_for(data.delete(OTHER + ME), timeout=5)
    deleting = asyncio.create_task(data.delete(ME))
    await asyncio.sleep(0.05)
    assert not deleting.done()
    release.set()
    counts = await deleting
    assert counts["memories"] == 1
    await learner.settle(OTHER)
    assert await count(migrated_sessions, "memories") == 1  # 只剩別人的
    # 刪掉的記憶不能在下一張卡片上說「我記住了」
    assert learner.take(ME, Scope(channel_id=1)) == []
    assert len(learner.take(OTHER, Scope(channel_id=1))) == 1
