"""`/記憶` 面板與 `&記憶` 的「🔒 開啟」按鈕（10 §6.2、07 §10、#137）。"""

import json
import re
from typing import Any

from shield_ai.adapters.discord.memory import (
    DM_ONLY_HIDDEN,
    EMPTY,
    EPISODES_HINT,
    NO_PENDING,
    PAGE_SIZE,
    PENDING_HINT,
    PENDING_SIZE,
    MemoryPanel,
    make_open_button,
    open_custom_id,
    open_prompt,
)
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.agent.inbound import Scope
from shield_ai.memory.episodes import EpisodeStore
from shield_ai.memory.store import ANYWHERE, DM_ONLY, PENDING, MemoryStore

DM = Scope(channel_id=5, bot_dm=True)
PUBLIC = Scope(channel_id=6, guild_id=7)


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.edited: list[Any] = []

    async def send_message(self, content: str, *, ephemeral: bool = False) -> None:
        self.sent.append((content, ephemeral))

    async def edit_message(self, *, view: Any) -> None:
        self.edited.append(view)


class FakeInteraction:
    def __init__(self, user_id: int = 1) -> None:
        self.user = type("U", (), {"id": user_id})()
        self.response = FakeResponse()


def dumped(view: Any) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


def button(view: Any, suffix: str) -> Any:
    [found] = [c for c in view.walk_children() if getattr(c, "custom_id", "").endswith(suffix)]
    return found


async def remember(
    store: MemoryStore, content: str, *, dm_only: bool = False, user: int = 1
) -> int:
    visibility = DM_ONLY if dm_only else ANYWHERE
    return await store.add(user, content, category="preference", visibility=visibility)


async def test_public_panel_hides_dm_only(memory_store: MemoryStore) -> None:
    await remember(memory_store, "不吃辣")
    await remember(memory_store, "有憂鬱症", dm_only=True)
    await remember(memory_store, "別人的記憶", user=2)

    public = dumped(await MemoryPanel(memory_store, 1, PUBLIC).render())
    assert "不吃辣" in public and "憂鬱" not in public and "別人" not in public
    assert "（1 條）" in public and DM_ONLY_HIDDEN in public

    dm = dumped(await MemoryPanel(memory_store, 1, DM).render())
    assert "有憂鬱症" in dm and "🔒 僅私訊" in dm and "（2 條）" in dm
    assert DM_ONLY_HIDDEN not in dm and "偏好" in dm


async def test_group_dm_is_not_bot_dm(memory_store: MemoryStore) -> None:
    await remember(memory_store, "有憂鬱症", dm_only=True)
    group = dumped(await MemoryPanel(memory_store, 1, Scope(channel_id=9)).render())
    assert "憂鬱" not in group


async def test_empty_panel(memory_store: MemoryStore) -> None:
    assert EMPTY in dumped(await MemoryPanel(memory_store, 1, DM).render())


async def test_delete_is_real_and_rerenders(memory_store: MemoryStore) -> None:
    keep = await remember(memory_store, "不吃辣")
    gone = await remember(memory_store, "養了兩隻貓")
    view = await MemoryPanel(memory_store, 1, DM).render()

    interaction = FakeInteraction()
    await button(view, f"del{gone}").callback(interaction)
    assert "養了兩隻貓" not in dumped(interaction.response.edited[0])
    [left] = await memory_store.recent(1, visibilities=(ANYWHERE,), limit=5)
    assert left.id == keep


async def test_pages_fit_message_limits(memory_store: MemoryStore) -> None:
    for i in range(PAGE_SIZE * 2 + 1):
        await remember(memory_store, f"第 {i} 條 " + "很長的內容" * 40)
    view = await MemoryPanel(memory_store, 1, PUBLIC).render()
    assert within_limits(view) and "1 / 3" in dumped(view)

    interaction = FakeInteraction()
    await button(view, "next").callback(interaction)
    assert "2 / 3" in dumped(interaction.response.edited[0])


async def press_open(custom_id: str) -> tuple[FakeInteraction, list[Any]]:
    opened: list[Any] = []

    async def opener(interaction: Any) -> None:
        opened.append(interaction)

    button_cls = make_open_button(opener)
    match = re.fullmatch(button_cls.__discord_ui_compiled_template__, custom_id)  # type: ignore[attr-defined]
    assert match is not None
    item = await button_cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
    interaction = FakeInteraction()
    await item.callback(interaction)  # type: ignore[arg-type]
    return interaction, opened


async def test_open_button_opens_own_panel() -> None:
    assert open_custom_id() in dumped(open_prompt())
    interaction, opened = await press_open(open_custom_id())
    assert opened == [interaction]
    expired, opened = await press_open("sa:0:open:memory:")
    assert opened == [] and expired.response.sent == [(theme.EXPIRED_BUTTON, True)]


async def guess(store: MemoryStore, content: str, *, user: int = 1) -> int:
    return await store.add(user, content, category="fact", visibility=ANYWHERE, status=PENDING)


async def test_review_pending(memory_store: MemoryStore) -> None:
    """推測的記憶（#221）：面板有「待確認（N）」，逐條確認或說不對，處理完回到記憶。"""
    await remember(memory_store, "不吃辣")
    student = await guess(memory_store, "可能是學生")
    taipei = await guess(memory_store, "可能住臺北")
    await guess(memory_store, "別人的推測", user=2)

    view = await MemoryPanel(memory_store, 1, DM).render()
    listed = dumped(view)
    assert "待確認（2）" in listed and "（1 條）" in listed and "可能是學生" not in listed

    interaction = FakeInteraction()
    await button(view, "review").callback(interaction)
    pending = dumped(interaction.response.edited[0])
    assert PENDING_HINT in pending and "可能是學生" in pending and "別人" not in pending

    await button(view, f"ok{student}").callback(FakeInteraction())
    await button(view, f"no{taipei}").callback(interaction)
    assert NO_PENDING in dumped(interaction.response.edited[-1])

    await button(view, "back").callback(interaction)
    back = dumped(interaction.response.edited[-1])
    assert "可能是學生" in back and "臺北" not in back and "待確認" not in back


async def test_review_fits_message_limits(memory_store: MemoryStore) -> None:
    for i in range(PAGE_SIZE + 1):
        await remember(memory_store, f"第 {i} 條 " + "很長的內容" * 40)
        await guess(memory_store, f"推測 {i} " + "很長的內容" * 40)
    view = await MemoryPanel(memory_store, 1, PUBLIC).render()
    assert within_limits(view)
    interaction = FakeInteraction()
    await button(view, "review").callback(interaction)
    assert within_limits(interaction.response.edited[0])
    assert dumped(interaction.response.edited[0]).count("✅") == PENDING_SIZE


# ── 回顧（#281）──


async def test_episodes_tab_lists_and_deletes(
    memory_store: MemoryStore, migrated_sessions: Any
) -> None:
    episodes = EpisodeStore(migrated_sessions)
    for i in range(PAGE_SIZE + 1):
        await episodes.add(
            1, f"s{i}", title=f"任務{i}", summary="摘要", artifacts=["a.md"], visibility=ANYWHERE
        )
    await episodes.add(1, "p", title="私事", summary="x", artifacts=[], visibility=DM_ONLY)
    await episodes.add(2, "o", title="別人的任務", summary="x", artifacts=[], visibility=ANYWHERE)

    view = await MemoryPanel(memory_store, 1, PUBLIC, episodes).render()
    assert f"回顧（{PAGE_SIZE + 1}）" in dumped(view)  # 公開頻道不算 dm_only 的
    interaction = FakeInteraction()
    await button(view, "list.episodes").callback(interaction)
    text = dumped(view)
    assert EPISODES_HINT in text and f"任務{PAGE_SIZE}" in text and "📎 1 個檔案" in text
    assert "私事" not in text and "別人的" not in text
    assert within_limits(view)

    [newest], _ = await episodes.page(1, visibilities=(ANYWHERE,), offset=0, limit=1)
    await button(view, f"del{newest.id}").callback(interaction)
    assert f"任務{PAGE_SIZE}" not in dumped(view)
    await button(view, "episodes.back").callback(interaction)
    assert f"回顧（{PAGE_SIZE}）" in dumped(view)


async def test_no_episodes_tab_without_episodes(
    memory_store: MemoryStore, migrated_sessions: Any
) -> None:
    view = await MemoryPanel(memory_store, 1, DM, EpisodeStore(migrated_sessions)).render()
    assert "回顧" not in dumped(view)
