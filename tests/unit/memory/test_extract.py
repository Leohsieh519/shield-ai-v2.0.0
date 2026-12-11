import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from shield_ai.agent.inbound import Scope
from shield_ai.memory.extract import MAX_CANDIDATES, AutoLearner, parse
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore
from shield_ai.memory.store import ANYWHERE, DM_ONLY, MemoryStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.providers.base import Message

DM = Scope(channel_id=5, bot_dm=True)
BOTH = (ANYWHERE, DM_ONLY)


def item(content: str, **overrides: Any) -> dict[str, Any]:
    base = {"content": content, "category": "fact", "sensitive": False, "about_user": True}
    return base | {"confidence": 0.9} | overrides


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
        item("可能喜歡貓", confidence=0.6),
        item("在學 Rust", replaces=other),  # 不能取代別人的記憶
    )
    saved = await auto.learn("s", 1, DM, "我在學 Rust", "加油")
    assert len(saved) == 1
    assert sorted(m.content for m in await memory_store.recent(1, visibilities=BOTH, limit=9)) == [
        "不吃辣",
        "在學 Rust",
    ]
    assert dict(auto.counts) == {"duplicate": 1, "low_confidence": 1, "saved": 1}
    with sqlite3.connect(tmp_path / "migrated.db") as conn:
        row = conn.execute(
            "SELECT source, confidence, status FROM memories WHERE id = ?", (saved[0],)
        ).fetchone()
        actors = conn.execute(
            "SELECT actor FROM memory_events WHERE memory_id = ?", (saved[0],)
        ).fetchall()
        assert conn.execute("SELECT status FROM memories WHERE id = ?", (other,)).fetchone() == (
            "active",
        )
    assert row == ("extracted", 0.9, "active") and actors == [("system",)]
    assert existing not in saved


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
