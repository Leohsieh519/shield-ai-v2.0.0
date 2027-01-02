import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from shield_ai.agent.inbound import Scope
from shield_ai.memory.extract import (
    CONTEXT_CHARS,
    CONTEXT_TURNS,
    MAX_CANDIDATES,
    AutoLearner,
    format_turn,
    parse,
)
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore
from shield_ai.memory.session import ConversationMemory
from shield_ai.memory.store import ANYWHERE, DM_ONLY, MemoryStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.providers.base import Message
from shield_ai.storage.conversations import ConversationRepo

DM = Scope(channel_id=5, bot_dm=True)
BOTH = (ANYWHERE, DM_ONLY)


def item(content: str, **overrides: Any) -> dict[str, Any]:
    base = {"content": content, "category": "fact", "sensitive": False, "about_user": True}
    return base | {"kind": "direct"} | overrides


def learner(store: MemoryStore, *memories: dict[str, Any]) -> AutoLearner:
    async def complete(user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        return "```json\n" + json.dumps({"memories": list(memories)}) + "\n```"

    return AutoLearner(store, complete, incognito=Incognito(), writes=TurnWrites())


def test_parse_accepts_fences_and_rejects_garbage() -> None:
    [c] = parse('好的：\n```json\n{"memories": [' + json.dumps(item("在學 Rust")) + "]}\n```")
    assert c.content == "在學 Rust" and c.replaces is None
    for bad in ("沒有 JSON", '{"memories": [{"content": ""}]}', "{壞掉的"):
        with pytest.raises(ValueError):
            parse(bad)


async def test_rules(memory_store: MemoryStore, tmp_path: Path) -> None:
    existing = await memory_store.add(1, "不吃辣", category="preference", visibility=ANYWHERE)
    other = await memory_store.add(2, "別人的記憶", category="fact", visibility=ANYWHERE)
    auto = learner(
        memory_store,
        item("不吃辣"),  # 重複
        item("可能喜歡貓", kind="inferred", replaces=existing),  # 待確認，不取代舊記憶
        item("在學 Rust", replaces=other),  # 不能取代別人的記憶
    )
    saved = await auto.learn("s", 1, DM, "我在學 Rust", "加油")
    assert len(saved) == 1
    assert sorted(m.content for m in await memory_store.recent(1, visibilities=BOTH, limit=9)) == [
        "不吃辣",
        "在學 Rust",
    ]
    assert dict(auto.counts) == {"duplicate": 1, "pending": 1, "saved": 1}
    [waiting], total = await memory_store.pending(1, visibilities=BOTH, limit=9)
    assert waiting.content == "可能喜歡貓" and total == 1
    with sqlite3.connect(tmp_path / "migrated.db") as conn:
        row = conn.execute(
            "SELECT source, confidence, status FROM memories WHERE id = ?", (saved[0],)
        ).fetchone()
        actors = conn.execute(
            "SELECT actor FROM memory_events WHERE memory_id = ?", (saved[0],)
        ).fetchall()
        for kept in (other, existing):
            status = conn.execute("SELECT status FROM memories WHERE id = ?", (kept,)).fetchone()
            assert status == ("active",)
    assert row == ("extracted", 1.0, "active") and actors == [("system",)]
    assert existing not in saved


async def test_replacing_dm_only_memory_stays_dm_only(memory_store: MemoryStore) -> None:
    old = await memory_store.add(1, "對花生過敏，愛吃甜點", category="fact", visibility=DM_ONLY)
    auto = learner(memory_store, item("對花生過敏，最愛吃蛋糕", replaces=old))
    [saved] = await auto.learn("s", 1, DM, "我最愛吃蛋糕", "好")
    assert await memory_store.recent(1, visibilities=(ANYWHERE,), limit=9) == []
    [kept] = await memory_store.recent(1, visibilities=BOTH, limit=9)
    assert kept.id == saved and kept.visibility == DM_ONLY


async def test_pending_is_not_repeated_and_capped(
    memory_store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    auto = learner(memory_store, item("可能是學生", kind="inferred"))
    await auto.learn("s", 1, DM, "考完試了", "辛苦了")
    await auto.learn("s", 1, DM, "又考完一科", "辛苦了")
    assert auto.counts["pending"] == 1 and auto.counts["duplicate"] == 1

    monkeypatch.setattr("shield_ai.memory.store.MAX_PENDING", 1)
    full = learner(memory_store, item("可能住臺北", kind="inferred"), item("在學 Rust"))
    assert len(await full.learn("s", 1, DM, "我在學 Rust", "加油")) == 1
    assert dict(full.counts) == {"pending_full": 1, "saved": 1}


async def test_at_most_a_few_per_turn(memory_store: MemoryStore) -> None:
    auto = learner(memory_store, *(item(f"事實{i}") for i in range(MAX_CANDIDATES + 2)))
    assert len(await auto.learn("s", 1, DM, "很多事", "好")) == MAX_CANDIDATES


async def test_settings_can_turn_off_learning(
    memory_store: MemoryStore, profile_store: ProfileStore
) -> None:
    async def complete(user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        return json.dumps({"memories": [item("在學 Rust")]})

    auto = AutoLearner(
        memory_store, complete, incognito=Incognito(), writes=TurnWrites(), profiles=profile_store
    )
    await profile_store.update(1, auto_learn=False)
    await profile_store.update(2, memory_enabled=False)
    assert await auto.learn("s", 1, DM, "我在學 Rust", "加油") == []
    assert await auto.learn("s", 2, DM, "我在學 Rust", "加油") == []
    assert auto.counts["disabled"] == 2
    assert len(await auto.learn("s", 3, DM, "我在學 Rust", "加油")) == 1


async def test_model_error_is_swallowed(memory_store: MemoryStore) -> None:
    async def broken(user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        raise RuntimeError("供應商掛了")

    auto = AutoLearner(memory_store, broken, incognito=Incognito(), writes=TurnWrites())
    assert await auto.learn("s", 1, DM, "我在學 Rust", "加油") == []
    assert auto.counts["failed"] == 1 and auto.take(1, DM) == []


async def test_full_is_counted(memory_store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_store, "_max_facts", 0)
    auto = learner(memory_store, item("在學 Rust"))
    assert await auto.learn("s", 1, DM, "我在學 Rust", "加油") == []
    assert auto.counts["full"] == 1


async def test_earlier_turns_are_context_only(
    memory_store: MemoryStore, conversation_repo: ConversationRepo
) -> None:
    """前面幾輪附在 `<earlier>`：這一輪本身不重複、只取最近幾輪、每則截短（#221）。"""
    conversations = ConversationMemory(conversation_repo)
    turns = [(f"問題{i}", f"回答{i}") for i in range(CONTEXT_TURNS + 1)]
    turns += [("明天天氣如何？", "你在哪個城市？" + "長" * CONTEXT_CHARS), ("臺灣", "臺灣明天有雨")]
    for question, answer in turns:
        await conversations.save_turn(await conversations.load(1, DM), question, answer, None)
    prompts: list[str] = []

    async def complete(user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        prompts.append(messages[-1].content)
        return json.dumps({"memories": [item("在臺灣", category="basic")]})

    auto = AutoLearner(
        memory_store,
        complete,
        incognito=Incognito(),
        writes=TurnWrites(),
        conversations=conversations,
    )
    assert len(await auto.learn("s", 1, DM, "臺灣", "臺灣明天有雨")) == 1
    earlier = prompts[0].split("<earlier>\n")[1].split("\n</earlier>")[0].splitlines()
    assert len(earlier) == CONTEXT_TURNS * 2
    assert earlier[0] == "使用者：問題2" and earlier[-2] == "使用者：明天天氣如何？"
    assert len(earlier[-1]) == len("助理：") + CONTEXT_CHARS
    assert (
        "<user>\n臺灣\n</user>" in prompts[0]
        and "臺灣明天有雨" not in prompts[0].split("<user>")[0]
    )


def test_format_turn_without_history() -> None:
    turn = format_turn("", [], "嗨", "你好", datetime(2027, 1, 2, tzinfo=UTC))
    assert "<earlier>" not in turn and "（沒有）" in turn
