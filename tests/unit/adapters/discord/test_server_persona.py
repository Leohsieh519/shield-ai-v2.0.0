"""`/伺服器設定` 的「伺服器人設」頁（10 §7、#734）。"""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.server import (
    DENIED,
    PERSONA_PAGE,
    ServerPanel,
    ServerSettings,
    make_server_command,
)
from shield_ai.adapters.discord.server_persona import (
    CHECKING,
    CLEARED,
    CLOSED,
    EMPTY_CONTENT,
    NONE,
    SAVED,
    PersonaModal,
    PersonaPage,
)
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.memory.guild import MAX_PERSONA_CHARS, MAX_PERSONA_NAME
from shield_ai.storage.guild_settings import GuildSettingsRepo

Sessions = async_sessionmaker[AsyncSession]
GUILD = 30


class FakeFlags:
    def __init__(self, on: bool = True) -> None:
        self.on = on

    async def enabled(self, key: str, **_: int | None) -> bool:
        assert key == "guild.persona"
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


async def screen(interaction: Any, text: str) -> str | None:
    return "⛔ 沒有通過審查" if "壞話" in text else None


@pytest.fixture
def servers(migrated_sessions: Sessions) -> ServerSettings:
    return ServerSettings(GuildSettingsRepo(migrated_sessions))


async def opened(servers: ServerSettings, *, on: bool = True) -> ServerPanel:
    """從指令打開，再切到這一頁。"""
    command = make_server_command(servers, persona=lambda: PersonaPage(screen, FakeFlags(on)))
    interaction = FakeInteraction()
    await command.callback(interaction)  # type: ignore[arg-type,call-arg]
    [view] = interaction.sent
    view.page = view.panel.page(PERSONA_PAGE, "guild_admin")
    view.render()
    assert isinstance(view, ServerPanel)
    return view


async def submit(view: ServerPanel, name: str, text: str) -> FakeInteraction:
    press = FakeInteraction()
    await item(view, "persona_edit").callback(press)
    [modal] = press.modals
    modal.name, modal.text = SimpleNamespace(value=name), SimpleNamespace(value=text)
    done = FakeInteraction()
    await modal.on_submit(done)
    return done


async def test_set_and_reset(servers: ServerSettings) -> None:
    view = await opened(servers)
    assert NONE in dumped(view) and CLOSED not in dumped(view)
    assert item(view, "persona_reset").disabled

    done = await submit(view, " 小\n盾 ", "活潑\n愛開玩笑")
    # 先回應「正在檢查」：審查可能超過 Discord 的 3 秒
    assert CHECKING in done.shown[0] and SAVED in done.shown[1] and "小 盾" in done.shown[1]
    assert (await servers.config(GUILD)).persona == ("小 盾", "活潑\n愛開玩笑")

    press = FakeInteraction()
    await item(view, "persona_reset").callback(press)
    assert CLEARED in press.shown[0] and NONE in press.shown[0]
    assert (await servers.config(GUILD)).persona is None


async def test_blocked_or_empty_keeps_the_old_one(servers: ServerSettings) -> None:
    view = await opened(servers)
    await submit(view, "小盾", "活潑")
    for name, text, reason in (
        ("小盾", "壞話", "沒有通過審查"),
        ("壞話", "活潑", "沒有通過審查"),
        (" ", "活潑", EMPTY_CONTENT),
    ):
        assert reason in (await submit(view, name, text)).shown[1]
    assert (await servers.config(GUILD)).persona == ("小盾", "活潑")


async def test_only_managers_even_when_submitting_the_form(servers: ServerSettings) -> None:
    view = await opened(servers)
    assert view.persona is not None
    modal = PersonaModal(view.persona, view, None)
    for target in (view, modal):
        other = FakeInteraction(manage_guild=False)
        assert not await target.interaction_check(other)  # type: ignore[arg-type]
        assert other.sent == [DENIED]


async def test_longest_persona_fits_and_closed_is_explained(servers: ServerSettings) -> None:
    view = await opened(servers, on=False)
    assert CLOSED in dumped(view)
    await submit(view, "*" * MAX_PERSONA_NAME, "*" * MAX_PERSONA_CHARS)  # `edit_message` 會檢查
    press = FakeInteraction()
    await item(view, "persona_edit").callback(press)
    assert press.modals[0].text.default == "*" * MAX_PERSONA_CHARS
