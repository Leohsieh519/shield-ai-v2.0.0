"""回答前由小模型挑記憶（#734）。"""

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from shield_ai.agent.inbound import Scope
from shield_ai.memory.retrieval import MAX_ITEMS, MemoryRetriever, context_block
from shield_ai.memory.selection import (
    MAX_QUESTION_CHARS,
    MAX_SELECTED,
    SELECT_FLAG,
    MemorySelector,
    format_choice,
    parse,
)
from shield_ai.memory.store import ANYWHERE, DM_ONLY, MemoryStore, StoredMemory
from shield_ai.providers.base import Message

DM = Scope(channel_id=5, bot_dm=True)
GUILD = Scope(channel_id=6, guild_id=7)


class FakeModel:
    def __init__(self, reply: str | Exception = '{"ids": []}') -> None:
        self.reply = reply
        self.prompts: list[str] = []

    async def __call__(self, user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        self.prompts.append(messages[-1].content)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class FakeFlags:
    def __init__(self, on: bool) -> None:
        self.on = on

    async def enabled(self, key: str, **_: int | None) -> bool:
        assert key == SELECT_FLAG
        return self.on


async def fill(store: MemoryStore) -> dict[str, int]:
    """不吃辣最舊，後面有很多不相關的：關鍵字與最近用過的都找不到它。"""
    ids = {"不吃辣": await store.add(1, "不吃辣", category="preference", visibility=ANYWHERE)}
    for i in range(MAX_ITEMS + 3):
        ids[f"雜項 {i}"] = await store.add(1, f"雜項 {i}", category="fact", visibility=ANYWHERE)
    ids["住高雄"] = await store.add(1, "住高雄", category="basic", visibility=ANYWHERE)
    ids["私訊的事"] = await store.add(1, "私訊的事", category="fact", visibility=DM_ONLY)
    return ids


async def contents(retriever: MemoryRetriever, scope: Scope = GUILD) -> list[str]:
    return [m.content for m in await retriever.relevant(1, scope, "推薦我晚餐")]


async def test_picks_memories_without_common_words(memory_store: MemoryStore) -> None:
    ids = await fill(memory_store)
    assert "不吃辣" not in await contents(MemoryRetriever(memory_store))

    model = FakeModel(f'{{"ids": [{ids["不吃辣"]}]}}')
    picked = await contents(MemoryRetriever(memory_store, selector=MemorySelector(model)))
    # 基本資料一律帶入，其他只帶挑中的，不用不相關的補滿
    assert picked == ["住高雄", "不吃辣"]
    assert "推薦我晚餐" in model.prompts[0] and "住高雄" not in model.prompts[0]


async def test_nothing_useful_brings_only_basics(memory_store: MemoryStore) -> None:
    await fill(memory_store)
    retriever = MemoryRetriever(memory_store, selector=MemorySelector(FakeModel()))
    assert await contents(retriever) == ["住高雄"]


@pytest.mark.parametrize("selects", [True, False])
async def test_pinned_memories_always_come_along(memory_store: MemoryStore, selects: bool) -> None:
    """釘選的一律帶入，不論由小模型挑或關鍵字檢索；僅私訊的釘選了也不進伺服器。"""
    ids = await fill(memory_store)
    both = (ANYWHERE, DM_ONLY)
    for name in ("不吃辣", "私訊的事"):
        assert await memory_store.pin(1, ids[name], True, visibilities=both)
    model = FakeModel()
    retriever = MemoryRetriever(memory_store, selector=MemorySelector(model) if selects else None)
    found = await contents(retriever)
    assert found[:2] == ["不吃辣", "住高雄"] and "私訊的事" not in found
    assert len(found) == (2 if selects else MAX_ITEMS)
    assert "私訊的事" in await contents(retriever, DM)
    assert all("不吃辣" not in p for p in model.prompts)  # 已經帶入的不用再挑


async def test_every_pin_and_basic_fits_without_a_model(memory_store: MemoryStore) -> None:
    """一律帶入的超過 5 條時全部帶入，不再補其他的。"""
    ids = await fill(memory_store)
    for i in range(MAX_ITEMS):
        await memory_store.pin(1, ids[f"雜項 {i}"], True, visibilities=(ANYWHERE,))
    found = await contents(MemoryRetriever(memory_store))
    assert len(found) == MAX_ITEMS + 1 and found[-1] == "住高雄"


async def test_dm_only_is_never_offered_in_a_guild(memory_store: MemoryStore) -> None:
    """模型就算回傳「僅私訊」的編號，公開頻道也不帶。"""
    ids = await fill(memory_store)
    model = FakeModel(f'{{"ids": [{ids["私訊的事"]}, 99999]}}')
    retriever = MemoryRetriever(memory_store, selector=MemorySelector(model))
    assert await contents(retriever) == ["住高雄"]
    assert "私訊的事" not in model.prompts[0]
    assert await contents(retriever, DM) == ["住高雄", "私訊的事"]


async def test_other_users_memories_are_never_offered(memory_store: MemoryStore) -> None:
    await fill(memory_store)
    other = await memory_store.add(2, "別人的事", category="fact", visibility=ANYWHERE)
    model = FakeModel(f'{{"ids": [{other}]}}')
    retriever = MemoryRetriever(memory_store, selector=MemorySelector(model))
    assert await contents(retriever) == ["住高雄"]
    assert "別人的事" not in model.prompts[0]


@pytest.mark.parametrize("reply", [RuntimeError("壞了"), "我覺得都有用", '{"ids": "3"}'])
async def test_falls_back_to_keywords(memory_store: MemoryStore, reply: str | Exception) -> None:
    await fill(memory_store)
    expected = await contents(MemoryRetriever(memory_store))
    retriever = MemoryRetriever(memory_store, selector=MemorySelector(FakeModel(reply)))
    picked = await contents(retriever)
    assert len(picked) == MAX_ITEMS
    assert set(picked) == set(expected)


async def test_falls_back_when_too_slow(memory_store: MemoryStore) -> None:
    await fill(memory_store)

    async def slow(user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        await asyncio.sleep(60)
        return ""

    retriever = MemoryRetriever(memory_store, selector=MemorySelector(slow, timeout_s=0.01))
    assert len(await contents(retriever)) == MAX_ITEMS


async def test_not_called_when_few_or_switched_off(memory_store: MemoryStore) -> None:
    model = FakeModel()
    for i in range(MAX_ITEMS):
        await memory_store.add(1, f"雜項 {i}", category="fact", visibility=ANYWHERE)
    few = MemoryRetriever(memory_store, selector=MemorySelector(model))
    assert len(await contents(few)) == MAX_ITEMS

    await memory_store.add(1, "再一條", category="fact", visibility=ANYWHERE)
    off = MemoryRetriever(memory_store, selector=MemorySelector(model), flags=FakeFlags(False))
    assert len(await contents(off)) == MAX_ITEMS
    assert model.prompts == []

    on = MemoryRetriever(memory_store, selector=MemorySelector(model), flags=FakeFlags(True))
    assert await contents(on) == []
    assert len(model.prompts) == 1


def memory(memory_id: int, content: str) -> StoredMemory:
    at = datetime(2027, 1, 1, 20, tzinfo=UTC)  # 台灣時間已經是 1/2
    return StoredMemory(memory_id, content, "fact", ANYWHERE, 0.5, 0, None, at)


async def test_pick_keeps_order_drops_repeats_and_caps() -> None:
    memories = [memory(i, f"事 {i}") for i in range(1, 10)]
    selector = MemorySelector(FakeModel('```json\n{"ids": [8, 2, 8, 1, 3, 4, 5]}\n```'))
    picked = await selector.pick(1, "s", memories, "問題")
    assert [m.id for m in picked] == [8, 2, 1, 3, 4]
    assert len(picked) == MAX_SELECTED


def test_format_keeps_the_question_after_a_long_text() -> None:
    earlier = [Message("user", "更早"), Message("assistant", "更早的回答")]
    earlier += [Message("user", "推薦餐廳"), Message("assistant", "甲和乙")]
    text = format_choice([memory(3, "不吃辣")], "長" * MAX_QUESTION_CHARS + "哪一家好", earlier)
    assert "- [#3] 不吃辣（2027-01-02）" in text
    assert "使用者：推薦餐廳\n助理：甲和乙" in text and "更早" not in text
    assert text.endswith("哪一家好\n</question>") and len(text) < MAX_QUESTION_CHARS + 200


def test_parse_rejects_other_formats() -> None:
    assert parse('好的 {"ids": [1]}') == [1]
    for bad in ("", "[1]", '{"id": 1}'):
        with pytest.raises(ValueError):
            parse(bad)


def test_context_shows_when_it_was_remembered() -> None:
    assert "- [#3] 不吃辣（2027-01-02）" in context_block([memory(3, "不吃辣")])
