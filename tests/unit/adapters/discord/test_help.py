"""`/說明` 面板與 `&說明` 的卡片（11 §1、§1.6、#134）。"""

import json
from typing import Any

import pytest

from shield_ai.adapters.discord.help import (
    ATTACHMENTS_TEXT,
    COMMANDS_TEXT,
    help_panel,
    help_prompt,
    make_banners,
    make_help_button,
    make_help_opener,
    open_custom_id,
)
from shield_ai.adapters.discord.inbound import default_prefixes
from shield_ai.adapters.discord.ui import ids, panel, theme
from shield_ai.adapters.discord.ui.budget import within_limits

PAGES = ["start", "commands", "conversation", "attachments", "memory"]


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, bool]] = []
        self.edited: list[Any] = []

    async def send_message(
        self, content: str | None = None, *, view: Any = None, ephemeral: bool = False
    ) -> None:
        self.sent.append((view if view is not None else content, ephemeral))

    async def edit_message(self, *, view: Any) -> None:
        self.edited.append(view)


class FakeInteraction:
    def __init__(self, values: list[str] | None = None, guild_id: int | None = None) -> None:
        self.user = type("U", (), {"id": 1, "display_name": "測試"})()
        self.guild_id = guild_id
        self.response = FakeResponse()
        self.data = {"values": values or []}


def dumped(view: Any) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


def test_every_page_is_visible_to_everyone() -> None:
    help_ = help_panel(("&",))
    for role in ("developer", "guild_admin", "user"):
        assert [p.key for p in help_.pages_for(role)] == PAGES


@pytest.mark.parametrize("key", PAGES)
def test_pages_render_within_limits(key: str) -> None:
    view = panel.PanelView(help_panel(("&",)), "user")
    view.page = help_panel(("&",)).page(key, "user") or view.page
    rendered = view.render()
    assert within_limits(rendered)
    text = dumped(rendered)
    # 頁面選單列出全部五頁
    for label in ("開始使用", "指令", "對話", "附件與連結", "記憶與隱私"):
        assert label in text


def test_start_page_shows_current_prefixes() -> None:
    text = dumped(panel.PanelView(help_panel(("&", "$ai")), "user").render())
    assert "目前的前綴：`&`、`$ai`" in text and "`&問 內容`" in text


def test_start_page_adds_space_after_word_prefix() -> None:
    text = dumped(panel.PanelView(help_panel(("metaai",)), "user").render())
    assert "`metaai 問 內容`" in text and "`metaai 明天台中會下雨嗎`" in text


def test_commands_page_lists_only_available_commands() -> None:
    for command in (
        "/問",
        "/新對話",
        "/無痕",
        "/記憶",
        "/設定",
        "/任務",
        "/模型",
        "/說明",
        "/伺服器設定",
    ):
        assert command in COMMANDS_TEXT
    # 還沒實作的指令不列（11 §1.6）
    for later in ("/瀏覽器",):
        assert later not in COMMANDS_TEXT


async def test_opener_starts_on_requested_page() -> None:
    interaction = FakeInteraction()
    await make_help_opener(default_prefixes)(interaction, "memory")  # type: ignore[arg-type]
    assert "## 🧠 記憶與隱私" in dumped(interaction.response.sent[0][0])
    unknown = FakeInteraction()
    await make_help_opener(default_prefixes)(unknown, "沒有這頁")  # type: ignore[arg-type]
    assert "## 📖 開始使用" in dumped(unknown.response.sent[0][0])


async def test_opener_shows_the_guilds_own_prefixes() -> None:
    async def prefixes(guild_id: int | None) -> tuple[str, ...]:
        return ("ai!",) if guild_id == 7 else ("&",)

    interaction = FakeInteraction(guild_id=7)
    await make_help_opener(prefixes)(interaction)  # type: ignore[arg-type]
    text = dumped(interaction.response.sent[0][0])
    assert "目前的前綴：`ai!`" in text and "`ai!問 內容`" in text


async def test_start_page_shows_campaign_banners() -> None:
    async def banners(interaction: Any) -> list[str]:
        return ["🎉 限時試用中"]

    interaction = FakeInteraction()
    await make_help_opener(default_prefixes, banners)(interaction)  # type: ignore[arg-type]
    assert "🎉 限時試用中" in dumped(interaction.response.sent[0][0])
    assert "🎉 限時試用中" not in dumped(help_prompt(("&",)))  # 公開的卡片不顯示


async def test_help_opens_when_billing_is_unavailable() -> None:
    class Broken:
        async def allowance(self, *args: Any) -> None:
            raise LookupError

    banners = make_banners(Broken())  # type: ignore[arg-type]
    interaction = FakeInteraction()
    await make_help_opener(default_prefixes, banners)(interaction)  # type: ignore[arg-type]
    assert "開始使用" in dumped(interaction.response.sent[0][0])


async def test_opener_sends_ephemeral_panel_and_switches_pages() -> None:
    interaction = FakeInteraction()
    await make_help_opener(default_prefixes)(interaction)  # type: ignore[arg-type]
    [(view, ephemeral)] = interaction.response.sent
    assert ephemeral and "開始使用" in dumped(view)

    switch = FakeInteraction(["memory"])
    await view._switch(switch)
    assert "## 🧠 記憶與隱私" in dumped(switch.response.edited[0])


def test_prompt_is_public_card_with_open_button() -> None:
    view = help_prompt(("&",))
    text = dumped(view)
    assert "## 📖 開始使用" in text and open_custom_id() in text
    assert within_limits(view)


async def test_open_button_opens_panel_for_clicker() -> None:
    opened: list[Any] = []

    async def open_help(interaction: Any, page: str) -> None:
        opened.append((interaction, page))

    button = make_help_button(open_help)(open_custom_id())
    interaction = FakeInteraction()
    await button.callback(interaction)  # type: ignore[arg-type]
    assert opened == [(interaction, "start")]

    # 引導區塊的「🧠 記憶說明」直接開記憶頁
    await make_help_button(open_help)(open_custom_id("memory")).callback(interaction)  # type: ignore[arg-type]
    assert opened[-1] == (interaction, "memory")


async def test_expired_open_button_is_refused() -> None:
    opened: list[Any] = []

    async def open_help(interaction: Any, page: str) -> None:
        opened.append((interaction, page))

    old = open_custom_id().replace(f"sa:{ids.VERSION}:", "sa:0:")
    interaction = FakeInteraction()
    await make_help_button(open_help)(old).callback(interaction)  # type: ignore[arg-type]
    assert opened == [] and interaction.response.sent == [(theme.EXPIRED_BUTTON, True)]


def test_attachments_page_matches_what_is_read_and_kept() -> None:
    """附件的文字會跟著對話存進 DB（12 §2.2），不能說「不會保存」。"""
    for kind in ("圖片", "PDF", "Word", "Excel", "PowerPoint"):
        assert kind in ATTACHMENTS_TEXT
    assert "只在這一題使用" not in ATTACHMENTS_TEXT
    assert "跟著對話保存" in ATTACHMENTS_TEXT and "30 天" in ATTACHMENTS_TEXT
