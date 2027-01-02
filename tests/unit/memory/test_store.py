import sqlite3
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from shield_ai.memory.store import ANYWHERE, DM_ONLY, MAX_PINNED, PENDING, MemoryFull, MemoryStore
from shield_ai.storage.db import create_engine

BOTH = (ANYWHERE, DM_ONLY)


async def add(store: MemoryStore, content: str, *, user: int = 1, dm_only: bool = False) -> int:
    visibility = DM_ONLY if dm_only else ANYWHERE
    return await store.add(user, content, category="fact", visibility=visibility)


async def found(
    store: MemoryStore, *terms: str, user: int = 1, vis: tuple[str, ...] = BOTH
) -> list[str]:
    return [m.content for m in await store.search(user, terms, visibilities=vis, limit=30)]


def rows(tmp_path: Path, sql: str) -> list[tuple[object, ...]]:
    with sqlite3.connect(tmp_path / "migrated.db") as conn:
        return conn.execute(sql).fetchall()


async def test_three_chars_use_fts_and_two_chars_use_like(memory_store: MemoryStore) -> None:
    await add(memory_store, "住在台中市西屯區")
    await add(memory_store, "在學 Rust")

    assert await found(memory_store, "台中市") == ["住在台中市西屯區"]
    # trigram 的 MATCH 查不到兩個字，要靠 LIKE（10 §5.2）
    assert await found(memory_store, "台中") == ["住在台中市西屯區"]
    assert await found(memory_store, "rust") == ["在學 Rust"]
    assert await found(memory_store, "高雄", "rust") == ["在學 Rust"]
    assert await found(memory_store, "高雄市") == []


async def test_more_matching_terms_rank_first(memory_store: MemoryStore) -> None:
    await add(memory_store, "喜歡喝深焙咖啡")
    for i in range(3):
        await add(memory_store, f"喜歡第 {i} 種顏色")
    best = await memory_store.search(1, ["喜歡", "深焙"], visibilities=BOTH, limit=2)
    assert [m.content for m in best] == ["喜歡喝深焙咖啡", "喜歡第 2 種顏色"]


async def test_like_wildcards_are_escaped(memory_store: MemoryStore) -> None:
    await add(memory_store, "不吃辣")
    assert await found(memory_store, "%") == []
    assert await found(memory_store, "_辣") == []


async def test_fts_query_quotes_are_escaped(memory_store: MemoryStore) -> None:
    await add(memory_store, '暱稱是 "阿明"')
    assert await found(memory_store, '"阿明"') == ['暱稱是 "阿明"']
    assert await found(memory_store, "OR NOT") == []


async def test_only_owner_and_allowed_visibility(memory_store: MemoryStore) -> None:
    await add(memory_store, "養了兩隻貓", user=1)
    await add(memory_store, "有憂鬱症", user=1, dm_only=True)
    await add(memory_store, "養了一隻狗", user=2)

    assert await found(memory_store, "養了", user=2) == ["養了一隻狗"]
    assert await found(memory_store, "憂鬱", vis=(ANYWHERE,)) == []
    assert await found(memory_store, "憂鬱") == ["有憂鬱症"]
    recent = await memory_store.recent(1, visibilities=(ANYWHERE,), limit=30)
    assert [m.content for m in recent] == ["養了兩隻貓"]


async def test_supersede_marks_old_and_records_events(
    memory_store: MemoryStore, tmp_path: Path
) -> None:
    old = await add(memory_store, "住台中")
    new = await memory_store.add(
        1, "搬到台北了", category="basic", visibility=ANYWHERE, supersedes=old
    )

    assert await found(memory_store, "台中") == []
    assert await found(memory_store, "台北") == ["搬到台北了"]
    assert rows(tmp_path, f"SELECT status, supersedes_id FROM memories WHERE id = {new}") == [
        ("active", old)
    ]
    assert rows(tmp_path, f"SELECT status FROM memories WHERE id = {old}") == [("superseded",)]
    assert rows(tmp_path, "SELECT memory_id, action, actor FROM memory_events ORDER BY id") == [
        (old, "create", "user"),
        (new, "create", "user"),
        (old, "update", "user"),
    ]


async def test_cannot_supersede_someone_elses_memory(
    memory_store: MemoryStore, tmp_path: Path
) -> None:
    other = await add(memory_store, "住高雄", user=2)
    await memory_store.add(1, "住台北", category="basic", visibility=ANYWHERE, supersedes=other)
    assert rows(tmp_path, f"SELECT status FROM memories WHERE id = {other}") == [("active",)]


async def test_limit_per_user(migrated_db: str) -> None:
    engine = create_engine(migrated_db)
    store = MemoryStore(async_sessionmaker(engine), max_facts=2)
    first = await add(store, "一")
    await add(store, "二")
    with pytest.raises(MemoryFull):
        await add(store, "三")
    await add(store, "別人的", user=2)
    # 取代舊記憶不會增加條數
    await store.add(1, "新的一", category="fact", visibility=ANYWHERE, supersedes=first)
    await engine.dispose()


async def test_delete_is_real_and_scoped(memory_store: MemoryStore, tmp_path: Path) -> None:
    mine = await add(memory_store, "不吃辣")
    secret = await add(memory_store, "有憂鬱症", dm_only=True)

    assert not await memory_store.delete(2, mine, visibilities=BOTH)
    assert not await memory_store.delete(1, secret, visibilities=(ANYWHERE,))
    assert await memory_store.delete(1, mine, visibilities=BOTH)
    assert not await memory_store.delete(1, mine, visibilities=BOTH)

    assert await found(memory_store, "不吃辣") == []
    assert rows(
        tmp_path, "SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH '不吃辣'"
    ) == [(0,)]
    assert rows(
        tmp_path, "SELECT memory_id, action FROM memory_events WHERE action = 'delete'"
    ) == [(mine, "delete")]


async def test_mark_used(memory_store: MemoryStore) -> None:
    memory_id = await add(memory_store, "不吃辣")
    await memory_store.mark_used([memory_id])
    [m] = await memory_store.recent(1, visibilities=BOTH, limit=1)
    assert m.use_count == 1 and m.last_used_at is not None


async def test_undo_restores_replaced_memory(memory_store: MemoryStore, tmp_path: Path) -> None:
    old = await add(memory_store, "住台中")
    new = await memory_store.add(1, "住台北", category="basic", visibility=ANYWHERE, supersedes=old)
    assert await found(memory_store, "台中") == []

    assert await memory_store.undo(2, [new]) == 0  # 不是本人的
    assert await memory_store.undo(1, [new]) == 1
    assert await memory_store.undo(1, [new]) == 0  # 已經復原過
    assert await found(memory_store, "台北") == []
    assert await found(memory_store, "台中") == ["住台中"]
    assert rows(tmp_path, "SELECT memory_id FROM memory_events WHERE action = 'reject'") == [(new,)]


async def test_old_undo_button_does_not_hit_a_newer_memory(memory_store: MemoryStore) -> None:
    # 在 `/記憶` 刪掉最新的一條、又記住另一件事之後，才按舊卡片上的「復原」
    old = await add(memory_store, "住台中")
    assert await memory_store.delete(1, old, visibilities=(ANYWHERE,))
    new = await add(memory_store, "對花生過敏")
    assert new != old
    assert await memory_store.undo(1, [old]) == 0
    assert await found(memory_store, "花生過敏") == ["對花生過敏"]


async def test_page_newest_first_with_total(memory_store: MemoryStore) -> None:
    ids = [await add(memory_store, f"第{i}條") for i in range(5)]
    await add(memory_store, "私訊才用", dm_only=True)
    await add(memory_store, "別人的", user=2)

    first, total = await memory_store.page(1, visibilities=(ANYWHERE,), offset=0, limit=2)
    assert total == 5 and [m.id for m in first] == ids[::-1][:2]
    last, _ = await memory_store.page(1, visibilities=(ANYWHERE,), offset=4, limit=2)
    assert [m.id for m in last] == [ids[0]]


async def test_pending_is_unused_until_confirmed(memory_store: MemoryStore, tmp_path: Path) -> None:
    """推測的記憶（#221）：確認前檢索、最近、面板都看不到；只有本人能確認或說不對。"""
    guess = await memory_store.add(
        1, "可能是學生", category="fact", visibility=ANYWHERE, status=PENDING
    )
    wrong = await memory_store.add(
        1, "可能住臺北", category="basic", visibility=ANYWHERE, status=PENDING
    )
    assert await found(memory_store, "學生") == []
    assert await memory_store.recent(1, visibilities=BOTH, limit=5) == []
    assert await memory_store.page(1, visibilities=BOTH, offset=0, limit=5) == ([], 0)
    waiting, total = await memory_store.pending(1, visibilities=BOTH, limit=5)
    assert [m.id for m in waiting] == [wrong, guess] and total == 2
    assert await memory_store.pending(2, visibilities=BOTH, limit=5) == ([], 0)

    # 別人不能確認、不能刪；`delete` 也刪不到待確認的
    assert not await memory_store.confirm(2, guess, visibilities=BOTH)
    assert not await memory_store.dismiss(2, wrong, visibilities=BOTH)
    assert not await memory_store.delete(1, wrong, visibilities=BOTH)

    assert await memory_store.confirm(1, guess, visibilities=BOTH)
    assert await memory_store.dismiss(1, wrong, visibilities=BOTH)
    assert not await memory_store.confirm(1, guess, visibilities=BOTH)
    assert await found(memory_store, "學生") == ["可能是學生"]
    assert rows(tmp_path, f"SELECT id FROM memories WHERE id = {wrong}") == []
    assert rows(tmp_path, "SELECT memory_id, action, actor FROM memory_events ORDER BY id")[2:] == [
        (guess, "confirm", "user"),
        (wrong, "dismiss", "user"),
    ]


async def test_pending_limit(memory_store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shield_ai.memory.store.MAX_PENDING", 1)
    await memory_store.add(1, "可能是學生", category="fact", visibility=ANYWHERE, status=PENDING)
    with pytest.raises(MemoryFull):
        await memory_store.add(
            1, "可能住臺北", category="fact", visibility=ANYWHERE, status=PENDING
        )
    # 待確認滿了不影響直接說的
    await add(memory_store, "在學 Rust")


async def test_edit_updates_search_and_only_own(memory_store: MemoryStore) -> None:
    """#734：改了內容，全文檢索也要跟著改；別人的、這裡看不到的不能改。"""
    mine = await add(memory_store, "住在台中市西屯區")
    private = await add(memory_store, "私訊的事", dm_only=True)

    async def edit(user: int, memory_id: int, vis: tuple[str, ...] = BOTH) -> bool:
        return await memory_store.edit(
            user,
            memory_id,
            "住在高雄市左營區",
            category="basic",
            visibility=ANYWHERE,
            visibilities=vis,
        )

    assert not await edit(2, mine) and not await edit(1, private, (ANYWHERE,))
    assert await edit(1, mine)
    assert await found(memory_store, "高雄市") == ["住在高雄市左營區"]
    assert await found(memory_store, "台中市") == []


async def test_pins_are_capped_and_private_ones_count(memory_store: MemoryStore) -> None:
    ids = [await add(memory_store, f"記憶 {i}", dm_only=i == 0) for i in range(MAX_PINNED + 1)]
    assert not await memory_store.pin(2, ids[0], True, visibilities=BOTH)
    for memory_id in ids[:-1]:
        assert await memory_store.pin(1, memory_id, True, visibilities=BOTH)
    with pytest.raises(MemoryFull):
        await memory_store.pin(1, ids[-1], True, visibilities=BOTH)
    assert len(await memory_store.pinned(1, visibilities=BOTH)) == MAX_PINNED  # 沒有多釘
    assert len(await memory_store.pinned(1, visibilities=(ANYWHERE,))) == MAX_PINNED - 1


async def test_replacing_a_pinned_memory_keeps_the_pin(memory_store: MemoryStore) -> None:
    old = await add(memory_store, "住台中")
    await memory_store.pin(1, old, True, visibilities=BOTH)
    new = await memory_store.add(1, "住臺北", category="basic", visibility=ANYWHERE, supersedes=old)
    assert [m.id for m in await memory_store.pinned(1, visibilities=BOTH)] == [new]
    await memory_store.undo(1, [new])
    assert [m.id for m in await memory_store.pinned(1, visibilities=BOTH)] == [old]
