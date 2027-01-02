"""`/記憶` 面板與 `&記憶` 的「🔒 開啟」按鈕（10 §6.2、07 §10、#137）。"""

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from shield_ai.adapters.discord.memory import (
    DM_ONLY_HIDDEN,
    EMPTY,
    EMPTY_CONTENT,
    EPISODES_HINT,
    FULL,
    GONE,
    INCOGNITO,
    MEMORY_OFF,
    NO_PENDING,
    PAGE_SIZE,
    PENDING_HINT,
    PENDING_SIZE,
    PINS_FULL,
    SAVED,
    SAVED_HIDDEN,
    USED_GONE,
    USED_MORE,
    USED_SIZE,
    MemoryModal,
    MemoryPanel,
    make_check,
    make_open_button,
    make_used_button,
    make_used_opener,
    memories_custom_id,
    open_custom_id,
    open_prompt,
    used_not_owner,
)
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.agent.inbound import Scope
from shield_ai.memory.episodes import EpisodeStore
from shield_ai.memory.expiry import TAIPEI, expires_at, last_day
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore
from shield_ai.memory.store import ANYWHERE, DM_ONLY, MAX_PINNED, PENDING, MemoryStore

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


async def test_temporary_shows_its_last_day(memory_store: MemoryStore) -> None:
    now = datetime.now(UTC)
    end = expires_at(now.astimezone(TAIPEI).date() + timedelta(days=3), now)
    await memory_store.add(1, "在臺北出差", category="basic", visibility=ANYWHERE, expires_at=end)
    assert end is not None
    shown = dumped(await MemoryPanel(memory_store, 1, PUBLIC).render())
    assert f"⏳ 只到 {last_day(end):%m/%d}" in shown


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
    await button(view, f"open{gone}").callback(interaction)
    await button(view, "detail.del").callback(interaction)
    assert "養了兩隻貓" not in dumped(interaction.response.edited[-1])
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


# ── 新增、修改、釘選（#734）──


class FakeForm(FakeInteraction):
    """按「新增」「修改」開表單，再送出。"""

    def __init__(self, user_id: int = 1) -> None:
        super().__init__(user_id)
        self.modals: list[MemoryModal] = []
        self.final: list[Any] = []
        self.response.send_modal = self._send_modal  # type: ignore[attr-defined]

    async def _send_modal(self, modal: MemoryModal) -> None:
        self.modals.append(modal)

    async def edit_original_response(self, *, view: Any) -> None:
        self.final.append(dumped(view))


def checker(refusal: str | None = None) -> tuple[Any, list[str]]:
    checked: list[str] = []

    async def check(interaction: Any, content: str) -> str | None:
        checked.append(content)
        return refusal

    return check, checked


async def fill_in(
    view: MemoryPanel, press: str, content: str, category: str = "fact", where: str = ANYWHERE
) -> str:
    """回傳送出後看到的面板。"""
    form = FakeForm()
    await button(view, press).callback(form)
    [modal] = form.modals
    modal.content._value = content
    modal.category._values = [category]
    modal.visibility._values = [where]
    await modal.on_submit(form)  # type: ignore[arg-type]
    return str(form.final[-1])


async def test_add_is_checked_then_saved(memory_store: MemoryStore) -> None:
    check, checked = checker()
    view = await MemoryPanel(memory_store, 1, PUBLIC, check=check).render()
    shown = await fill_in(view, "list.add", "  養了一隻\n柴犬 ", "preference")
    assert checked == ["養了一隻 柴犬"] and SAVED in shown and "養了一隻 柴犬" in shown
    [saved] = await memory_store.recent(1, visibilities=(ANYWHERE,), limit=5)
    assert (saved.content, saved.category) == ("養了一隻 柴犬", "preference")


async def test_refused_or_blank_is_not_saved(memory_store: MemoryStore) -> None:
    check, checked = checker("審查暫時無法使用")
    view = await MemoryPanel(memory_store, 1, PUBLIC, check=check).render()
    assert "審查暫時無法使用" in await fill_in(view, "list.add", "不吃辣")
    assert EMPTY_CONTENT in await fill_in(view, "list.add", "  ")
    assert checked == ["不吃辣"]

    kept = await remember(memory_store, "住高雄")
    await view.render()
    await button(view, f"open{kept}").callback(FakeInteraction())
    assert "審查暫時無法使用" in await fill_in(view, "detail.edit", "住臺北")
    memories = await memory_store.recent(1, visibilities=(ANYWHERE, DM_ONLY), limit=5)
    assert [m.content for m in memories] == ["住高雄"]


async def test_edit_changes_the_same_memory(memory_store: MemoryStore) -> None:
    check, _ = checker()
    edited = await remember(memory_store, "住高雄")
    view = await MemoryPanel(memory_store, 1, PUBLIC, check=check).render()
    form = FakeForm()
    await button(view, f"open{edited}").callback(form)
    await button(view, "detail.edit").callback(form)
    assert form.modals[0].content.default == "住高雄"

    assert SAVED in await fill_in(view, "detail.edit", "住臺北", "basic")
    [saved] = await memory_store.recent(1, visibilities=(ANYWHERE,), limit=5)
    assert (saved.id, saved.content, saved.category) == (edited, "住臺北", "basic")
    # 改成只在私訊使用：公開頻道的面板立刻看不到
    shown = await fill_in(view, "detail.edit", "住臺北", "basic", DM_ONLY)
    assert SAVED_HIDDEN in shown and "住臺北" not in shown


async def test_full_memory_says_so(migrated_sessions: Any) -> None:
    store = MemoryStore(migrated_sessions, max_facts=1)
    await remember(store, "不吃辣")
    view = await MemoryPanel(store, 1, DM, check=checker()[0]).render()
    assert FULL in await fill_in(view, "list.add", "住高雄")


async def test_without_a_check_nothing_can_be_written(memory_store: MemoryStore) -> None:
    only = await remember(memory_store, "不吃辣")
    view = await MemoryPanel(memory_store, 1, DM).render()
    assert "list.add" not in dumped(view)
    await button(view, f"open{only}").callback(FakeInteraction())
    assert "detail.edit" not in dumped(view) and "detail.pin" in dumped(view)


async def test_pin_moves_to_the_top_and_is_capped(memory_store: MemoryStore) -> None:
    ids = [await remember(memory_store, f"記憶 {i}") for i in range(MAX_PINNED + 1)]
    view = await MemoryPanel(memory_store, 1, DM).render()

    async def toggle(memory_id: int) -> str:
        interaction = FakeInteraction()
        await button(view, f"open{memory_id}").callback(interaction)
        await button(view, "detail.pin").callback(interaction)
        shown = dumped(view)
        await button(view, "detail.back").callback(interaction)
        return shown

    assert "取消釘選" in await toggle(ids[0])
    first, *_ = (await memory_store.page(1, visibilities=(ANYWHERE,), offset=0, limit=9))[0]
    assert first.id == ids[0] and first.pinned
    for memory_id in ids[1:-1]:
        await toggle(memory_id)
    assert PINS_FULL in await toggle(ids[-1])
    await toggle(ids[0])
    assert PINS_FULL not in await toggle(ids[-1])


async def test_memory_deleted_elsewhere(memory_store: MemoryStore) -> None:
    gone = await remember(memory_store, "不吃辣")
    view = await MemoryPanel(memory_store, 1, DM).render()
    await memory_store.delete(1, gone, visibilities=(ANYWHERE,))
    await button(view, f"open{gone}").callback(FakeInteraction())
    assert GONE in dumped(view) and EMPTY in dumped(view)


async def test_full_page_with_every_tab_fits(
    memory_store: MemoryStore, migrated_sessions: Any
) -> None:
    episodes = EpisodeStore(migrated_sessions)
    await episodes.add(1, "s", title="任務", summary="摘要", artifacts=[], visibility=ANYWHERE)
    await guess(memory_store, "可能是學生")
    for _ in range(PAGE_SIZE + 1):
        last = await remember(memory_store, "*" * 200)
    view = await MemoryPanel(memory_store, 1, PUBLIC, episodes, checker()[0]).render()
    assert within_limits(view)
    await button(view, f"open{last}").callback(FakeInteraction())
    assert within_limits(view) and "…" not in dumped(view)  # 看得到完整內容


async def test_check_follows_incognito_and_settings(migrated_sessions: Any) -> None:
    """無痕、關閉記憶時不寫入，也不送審查；其他時候照審查的結果。"""
    screen, screened = checker("不符合使用規範")
    profiles, incognito = ProfileStore(migrated_sessions), Incognito()
    check = make_check(profiles, incognito, screen)
    interaction: Any = FakeInteraction()
    assert await check(interaction, "不吃辣") == "不符合使用規範"

    incognito.toggle(1)
    assert await check(interaction, "不吃辣") == INCOGNITO
    incognito.toggle(1)
    await profiles.update(1, memory_enabled=False)
    assert await check(interaction, "不吃辣") == MEMORY_OFF
    assert screened == ["不吃辣"]


# ── 回答卡的「🧠 參考的記憶」（#734）──


async def press_used(store: MemoryStore, custom_id: str, user_id: int, *, dm: bool) -> Any:
    shown: list[Any] = []
    replied: list[str] = []

    async def send_message(text: str = "", *, view: Any = None, ephemeral: bool) -> None:
        assert ephemeral
        replied.append(text)
        shown.append(view)

    button_cls = make_used_button(make_used_opener(store))
    match = re.fullmatch(button_cls.__discord_ui_compiled_template__, custom_id)  # type: ignore[attr-defined]
    assert match is not None
    item = await button_cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
    interaction: Any = SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        channel_id=5,
        guild_id=None if dm else 7,
        context=SimpleNamespace(dm_channel=dm),
        response=SimpleNamespace(send_message=send_message),
    )
    await item.callback(interaction)
    return shown[0] or replied[0]


async def test_used_button_lists_only_those_and_only_for_the_asker(
    memory_store: MemoryStore,
) -> None:
    used = await remember(memory_store, "不吃辣")
    private = await remember(memory_store, "有憂鬱症", dm_only=True)
    await remember(memory_store, "沒用到的")
    others = await remember(memory_store, "別人的記憶", user=2)
    custom_id = memories_custom_id(1, [used, private, others])

    assert await press_used(memory_store, custom_id, 2, dm=False) == used_not_owner(1)
    assert await press_used(memory_store, "sa:0:memories:1:3", 1, dm=False) == theme.EXPIRED_BUTTON
    public = dumped(await press_used(memory_store, custom_id, 1, dm=False))
    assert "不吃辣" in public and "（1 條）" in public
    assert "憂鬱" not in public and "沒用到的" not in public and "別人" not in public
    assert "有憂鬱症" in dumped(await press_used(memory_store, custom_id, 1, dm=True))


async def test_used_panel_can_delete_and_show_everything(memory_store: MemoryStore) -> None:
    used = await remember(memory_store, "不吃辣")
    await remember(memory_store, "沒用到的")
    view = await press_used(memory_store, memories_custom_id(1, [used]), 1, dm=True)
    await button(view, f"used.open{used}").callback(FakeInteraction())
    await button(view, "detail.del").callback(FakeInteraction())
    assert USED_GONE in dumped(view)
    await button(view, "used.all").callback(FakeInteraction())
    assert "沒用到的" in dumped(view)


async def test_many_used_memories_fit_and_keep_the_picked_ones(memory_store: MemoryStore) -> None:
    """一律帶入的在前面；放不下時先省略它們，挑出來的一定看得到。"""
    used = [await remember(memory_store, f"記憶 {i} " + "*" * 190) for i in range(USED_SIZE + 2)]
    view = await press_used(memory_store, memories_custom_id(1, used), 1, dm=True)
    shown = dumped(view)
    assert within_limits(view) and USED_MORE in shown
    assert f"記憶 {USED_SIZE + 1} " in shown and "記憶 0 " not in shown
