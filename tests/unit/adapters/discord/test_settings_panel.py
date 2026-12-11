"""`/設定` 面板、`&設定` 的「🔒 開啟」與引導區塊的「⚙️ 快速設定」（10 §3、#135）。"""

import json
from typing import Any

from discord import ui

from shield_ai.adapters.discord.settings import (
    BAD_TIMEZONE,
    SAVED,
    BasicModal,
    QuickSetupModal,
    SettingsPanel,
    make_open_button,
    make_settings_opener,
    make_setup_button,
    open_custom_id,
    open_prompt,
    setup_custom_id,
)
from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.memory.profile import Profile, ProfileStore


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, bool]] = []
        self.edited: list[Any] = []
        self.modals: list[ui.Modal] = []

    async def send_message(
        self, content: str | None = None, *, view: Any = None, ephemeral: bool = False
    ) -> None:
        self.sent.append((content if view is None else view, ephemeral))

    async def edit_message(self, *, view: Any) -> None:
        self.edited.append(view)

    async def send_modal(self, modal: ui.Modal) -> None:
        self.modals.append(modal)


class FakeInteraction:
    def __init__(self, user_id: int = 1, values: list[str] | None = None) -> None:
        self.user = type("U", (), {"id": user_id})()
        self.data = {"values": values or []}
        self.response = FakeResponse()


def dumped(view: Any) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


def item(view: Any, suffix: str) -> Any:
    [found] = [c for c in view.walk_children() if getattr(c, "custom_id", "").endswith(suffix)]
    return found


async def panel(store: ProfileStore, page: str = "basic") -> SettingsPanel:
    view = SettingsPanel(store, 1, await store.get(1))
    view.page = view.panel.page(page, "user") or view.page
    return view.render()  # type: ignore[return-value]


async def test_pages_render_within_limits(profile_store: ProfileStore) -> None:
    await profile_store.update(1, display_name="小明", tone="casual", emoji=False)
    basic = await panel(profile_store)
    assert within_limits(basic) and "小明" in dumped(basic)
    answer = await panel(profile_store, "answer")
    text = dumped(answer)
    assert within_limits(answer) and "輕鬆" in text and "不要使用" in text


async def test_select_saves_immediately(profile_store: ProfileStore) -> None:
    view = await panel(profile_store, "answer")
    interaction = FakeInteraction(values=["long"])
    await item(view, "answer.length").callback(interaction)
    assert (await profile_store.get(1)).length == "long"
    assert "詳細" in dumped(interaction.response.edited[0])

    # 不在選項裡的值（偽造）不寫入
    await item(view, "answer.tone").callback(FakeInteraction(values=["rude"]))
    assert (await profile_store.get(1)).tone is None

    await item(view, "answer.emoji").callback(FakeInteraction(values=["off"]))
    assert (await profile_store.get(1)).emoji is False


async def test_default_language_is_stored_as_unset(profile_store: ProfileStore) -> None:
    view = await panel(profile_store)
    await item(view, "basic.lang").callback(FakeInteraction(values=["en"]))
    assert (await profile_store.get(1)).language == "en"
    await item(view, "basic.lang").callback(FakeInteraction(values=["zh-TW"]))
    assert (await profile_store.get(1)).language is None


async def test_reset_clears_only_current_page(profile_store: ProfileStore) -> None:
    await profile_store.update(1, display_name="小明", tone="casual")
    view = await panel(profile_store, "answer")
    await item(view, "answer.reset").callback(FakeInteraction())
    assert await profile_store.get(1) == Profile(display_name="小明")


async def test_basic_modal_validates_timezone(profile_store: ProfileStore) -> None:
    view = await panel(profile_store)
    interaction = FakeInteraction()
    await item(view, "basic.edit").callback(interaction)
    [modal] = interaction.response.modals
    assert isinstance(modal, BasicModal)

    modal.name._value = "  小明  "
    modal.city._value = "台中"
    modal.timezone._value = "Mars/Base"
    bad = FakeInteraction()
    await modal.on_submit(bad)  # type: ignore[arg-type]
    assert bad.response.sent == [(BAD_TIMEZONE, True)]
    assert await profile_store.get(1) == Profile()

    modal.timezone._value = "Asia/Tokyo"
    await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
    assert await profile_store.get(1) == Profile(
        display_name="小明", city="台中", timezone="Asia/Tokyo"
    )

    # 留白 = 恢復預設
    modal.city._value = " "
    await modal.on_submit(FakeInteraction())  # type: ignore[arg-type]
    assert (await profile_store.get(1)).city is None


async def test_opener_shows_own_settings(profile_store: ProfileStore) -> None:
    await profile_store.update(2, display_name="別人")
    interaction = FakeInteraction(user_id=1)
    await make_settings_opener(profile_store)(interaction)  # type: ignore[arg-type]
    [(view, ephemeral)] = interaction.response.sent
    assert ephemeral and "別人" not in dumped(view)


async def test_prefix_open_button(profile_store: ProfileStore) -> None:
    assert open_custom_id() in dumped(open_prompt())
    opened: list[int] = []

    async def open_settings(interaction: Any) -> None:
        opened.append(interaction.user.id)

    Button = make_open_button(open_settings)
    await Button(open_custom_id()).callback(FakeInteraction(user_id=3))  # type: ignore[arg-type]
    assert opened == [3]

    expired = FakeInteraction()
    old = open_custom_id().replace(f"sa:{ids.VERSION}:", "sa:0:")
    await Button(old).callback(expired)  # type: ignore[arg-type]
    assert expired.response.sent == [(theme.EXPIRED_BUTTON, True)]


async def test_quick_setup_saves_presser_settings(profile_store: ProfileStore) -> None:
    Button = make_setup_button(profile_store)
    interaction = FakeInteraction(user_id=5)
    await Button(setup_custom_id()).callback(interaction)  # type: ignore[arg-type]
    [modal] = interaction.response.modals
    assert isinstance(modal, QuickSetupModal)

    modal.name._value = "阿明"
    modal.city._value = "高雄"
    modal.length._values = ["short"]  # type: ignore[attr-defined]
    done = FakeInteraction(user_id=5)
    await modal.on_submit(done)  # type: ignore[arg-type]
    assert done.response.sent == [(SAVED, True)]
    assert await profile_store.get(5) == Profile(display_name="阿明", city="高雄", length="short")
    assert await profile_store.get(1) == Profile()
