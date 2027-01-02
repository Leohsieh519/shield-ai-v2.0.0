"""`/伺服器設定` 的「伺服器資料」頁（10 §7、#734）。"""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.server import (
    DENIED,
    INFO_PAGE,
    ServerPanel,
    ServerSettings,
    make_server_command,
)
from shield_ai.adapters.discord.server_info import (
    CHECKING,
    CLOSED,
    DELETED,
    EMPTY,
    EMPTY_CONTENT,
    FULL,
    GONE,
    PAGE_SIZE,
    SAVED,
    InfoModal,
    InfoPage,
)
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.memory.guild import MAX_ENTRIES, MAX_ENTRY_CHARS, GuildInfoStore
from shield_ai.storage.guild_settings import GuildSettingsRepo

Sessions = async_sessionmaker[AsyncSession]
GUILD = 30


class FakeFlags:
    def __init__(self, on: bool = True) -> None:
        self.on = on

    async def enabled(self, key: str, **_: int | None) -> bool:
        assert key == "memory.guild"
        return self.on


class FakeInteraction:
    def __init__(self, *, manage_guild: bool = True) -> None:
        self.user = SimpleNamespace(id=5)
        self.guild_id = GUILD
        self.permissions = SimpleNamespace(manage_guild=manage_guild)
        self.response = self
        self.sent: list[Any] = []
        self.shown: list[str] = []
        self.modals: list[Any] = []

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        self.sent.append(content or kwargs["view"])

    async def edit_message(self, *, view: Any) -> None:
        assert within_limits(view)
        self.shown.append(dumped(view))

    edit_original_response = edit_message

    async def send_modal(self, modal: Any) -> None:
        self.modals.append(modal)


def dumped(view: Any) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


def item(view: Any, suffix: str) -> Any:
    [found] = [c for c in view.walk_children() if getattr(c, "custom_id", "").endswith(suffix)]
    return found


@pytest.fixture
def store(migrated_sessions: Sessions) -> GuildInfoStore:
    return GuildInfoStore(migrated_sessions)


async def screen(interaction: Any, text: str) -> str | None:
    return "⛔ 沒有通過審查" if "壞話" in text else None


async def opened(store: GuildInfoStore, sessions: Sessions, *, on: bool = True) -> ServerPanel:
    info = InfoPage(store, screen, FakeFlags(on), GUILD)
    await info.load()
    view = ServerPanel(ServerSettings(GuildSettingsRepo(sessions)), GUILD, ("&",), info=info)
    page = view.panel.page(INFO_PAGE, "guild_admin")
    assert page is not None
    view.page = page
    view.render()
    return view


async def submit(view: ServerPanel, button: str, content: str) -> FakeInteraction:
    """按按鈕打開表單，填好送出。"""
    press = FakeInteraction()
    await item(view, button).callback(press)
    [modal] = press.modals
    modal.content = SimpleNamespace(value=content)
    done = FakeInteraction()
    await modal.on_submit(done)
    return done


async def pick(view: ServerPanel, entry_id: int) -> FakeInteraction:
    select = item(view, "info_pick")
    select._values = [str(entry_id)]
    interaction = FakeInteraction()
    await select.callback(interaction)
    return interaction


async def test_add_edit_and_delete(store: GuildInfoStore, migrated_sessions: Sessions) -> None:
    view = await opened(store, migrated_sessions)
    assert EMPTY in dumped(view) and CLOSED not in dumped(view)

    added = await submit(view, "info_add", "禁止\n宣傳")
    # 先回應「正在檢查」，再顯示結果：審查可能超過 Discord 的 3 秒
    assert CHECKING in added.shown[0] and SAVED in added.shown[1]
    [entry] = await store.entries(GUILD)
    assert entry.content == "禁止 宣傳" and "禁止 宣傳" in added.shown[1]

    assert "這條資料" in (await pick(view, entry.id)).shown[0]
    edited = await submit(view, "info_edit", "可以宣傳")
    assert SAVED in edited.shown[1] and "可以宣傳" in edited.shown[1]

    press = FakeInteraction()
    await item(view, "info_delete").callback(press)
    assert DELETED in press.shown[0] and EMPTY in press.shown[0]
    assert await store.entries(GUILD) == []


async def test_blocked_or_empty_is_not_saved(
    store: GuildInfoStore, migrated_sessions: Sessions
) -> None:
    view = await opened(store, migrated_sessions)
    assert "沒有通過審查" in (await submit(view, "info_add", "壞話")).shown[1]
    assert EMPTY_CONTENT in (await submit(view, "info_add", " \n ")).shown[1]
    assert await store.entries(GUILD) == []


async def test_only_managers_even_when_submitting_the_form(
    store: GuildInfoStore, migrated_sessions: Sessions
) -> None:
    view = await opened(store, migrated_sessions)
    assert view.info is not None
    modal = InfoModal(view.info, view, None)
    for target in (view, modal):
        other = FakeInteraction(manage_guild=False)
        assert not await target.interaction_check(other)  # type: ignore[arg-type]
        assert other.sent == [DENIED]
    assert await modal.interaction_check(FakeInteraction())  # type: ignore[arg-type]


async def test_full_list_fits_and_pages(store: GuildInfoStore, migrated_sessions: Sessions) -> None:
    for i in range(MAX_ENTRIES):
        await store.add(GUILD, f"{i:02}" + "*" * (MAX_ENTRY_CHARS - 2), 5)
    view = await opened(store, migrated_sessions)
    assert within_limits(view)
    assert len(item(view, "info_pick").options) == PAGE_SIZE
    assert item(view, "info_prev").disabled and not item(view, "info_next").disabled

    await item(view, "info_next").callback(FakeInteraction())
    assert item(view, "info_next").disabled
    last = (await store.entries(GUILD))[-1]
    await pick(view, last.id)  # 最長的內容跳脫後也放得下（`edit_message` 會檢查）
    await item(view, "info_back").callback(FakeInteraction())
    assert FULL in (await submit(view, "info_add", "再一條")).shown[1]


async def test_deleted_elsewhere_and_closed(
    store: GuildInfoStore, migrated_sessions: Sessions
) -> None:
    entry = await store.add(GUILD, "禁止宣傳", 5)
    view = await opened(store, migrated_sessions, on=False)
    assert CLOSED in dumped(view)
    await pick(view, entry)
    await store.delete(GUILD, entry, 6)
    assert GONE in (await submit(view, "info_edit", "改一下")).shown[1]


async def test_command_loads_the_page(store: GuildInfoStore, migrated_sessions: Sessions) -> None:
    await store.add(GUILD, "禁止宣傳", 5)
    command = make_server_command(
        ServerSettings(GuildSettingsRepo(migrated_sessions)),
        info=lambda guild_id: InfoPage(store, screen, FakeFlags(), guild_id),
    )
    interaction = FakeInteraction()
    await command.callback(interaction)  # type: ignore[arg-type,call-arg]
    [view] = interaction.sent
    view.page = view.panel.page(INFO_PAGE, "guild_admin")
    assert "禁止宣傳" in dumped(view.render())
