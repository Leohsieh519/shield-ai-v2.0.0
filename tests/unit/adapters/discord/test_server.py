"""`/伺服器設定` 的「前綴」頁（11 §1.1，#133）。"""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.adapters.discord.inbound import to_inbound
from shield_ai.adapters.discord.server import (
    DENIED,
    PrefixModal,
    ServerPanel,
    ServerSettings,
    make_server_command,
    parse_prefixes,
    prefix_error,
)
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.storage.guild_settings import GuildSettingsRepo

GUILD = 30


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[tuple[str | None, Any]] = []
        self.edited: list[Any] = []
        self.modals: list[Any] = []

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        self.sent.append((content, kwargs.get("view")))

    async def edit_message(self, **kwargs: Any) -> None:
        self.edited.append(kwargs.get("view"))

    async def send_modal(self, modal: Any) -> None:
        self.modals.append(modal)


class FakeFollowup:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, content: str, **_: Any) -> None:
        self.sent.append(content)


class FakeInteraction:
    def __init__(self, *, manage_guild: bool = True, guild_id: int | None = GUILD) -> None:
        self.user = SimpleNamespace(id=5)
        self.guild_id = guild_id
        self.permissions = SimpleNamespace(manage_guild=manage_guild)
        self.response = FakeResponse()
        self.followup = FakeFollowup()


@pytest.fixture
def settings(db_sessions: async_sessionmaker[AsyncSession]) -> ServerSettings:
    return ServerSettings(GuildSettingsRepo(db_sessions))


def dumped(view: Any) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


@pytest.mark.parametrize(
    ("prefix", "ok"),
    [
        ("metaai", True),
        ("$ai", True),
        ("hello!ai", True),
        ("x" * 12, True),
        ("x" * 13, False),
        ("meta ai", False),
        ("/ai", False),
        ("@ai", False),
        ("#ai", False),
        ("<ai", False),
        ("／ai", False),  # 全形斜線 NFKC 後也是 `/`
    ],
)
def test_prefix_rules(prefix: str, ok: bool) -> None:
    assert (prefix_error(prefix) is None) is ok


def test_parse_prefixes() -> None:
    assert parse_prefixes("metaai\n\n$ai\n", keep_default=True) == (["&", "metaai", "$ai"], [])
    assert parse_prefixes("metaai", keep_default=False) == (["metaai"], [])
    # 全形、大小寫相同的視為重複；`&` 本身不算自訂前綴
    assert parse_prefixes("MetaAI\nｍｅｔａａｉ\n＆", keep_default=True) == (["&", "MetaAI"], [])
    # 沒有自訂前綴：改回預設（就算選了不保留 `&`）
    assert parse_prefixes("", keep_default=False) == ([], [])
    _, errors = parse_prefixes("a!\nb!\nc!\nd!", keep_default=True)
    assert errors == ["自訂前綴最多 3 個"]
    _, errors = parse_prefixes("/ai\nok!", keep_default=True)
    assert len(errors) == 1 and "/ai" in errors[0]


async def test_settings_cache_and_dm(settings: ServerSettings) -> None:
    assert await settings.prefixes(None) == ("&",)
    assert await settings.prefixes(GUILD) == ("&",)
    await settings.set_prefixes(GUILD, ["metaai"], actor_id=5)
    assert await settings.prefixes(GUILD) == ("metaai",)
    # 私訊一律是預設前綴
    assert await settings.prefixes(None) == ("&",)


async def test_command_requires_manage_guild(settings: ServerSettings) -> None:
    command = make_server_command(settings)
    denied = FakeInteraction(manage_guild=False)
    await command.callback(denied)  # type: ignore[arg-type]
    assert denied.response.sent == [(DENIED, None)]

    allowed = FakeInteraction()
    await command.callback(allowed)  # type: ignore[arg-type]
    [(_, view)] = allowed.response.sent
    assert isinstance(view, ServerPanel) and within_limits(view)
    assert "目前的前綴：`&`" in dumped(view)


async def test_buttons_check_permission_again(settings: ServerSettings) -> None:
    view = ServerPanel(settings, GUILD, ("&",))
    other = FakeInteraction(manage_guild=False)
    assert not await view.interaction_check(other)  # type: ignore[arg-type]
    assert other.response.sent == [(DENIED, None)]


async def test_modal_saves_prefixes_and_parser_uses_them(settings: ServerSettings) -> None:
    view = ServerPanel(settings, GUILD, ("&",))
    modal = PrefixModal(view)
    modal.prefixes._value = "metaai\n!"
    modal.keep._values = ["no"]
    interaction = FakeInteraction()
    await modal.on_submit(interaction)  # type: ignore[arg-type]

    assert await settings.prefixes(GUILD) == ("metaai", "!")
    assert "目前的前綴：`metaai`、`!`" in dumped(interaction.response.edited[0])
    # `!` 和熱門 bot 一樣：提醒，但仍然存下來
    assert "`!`" in interaction.followup.sent[0]

    guild = SimpleNamespace(id=GUILD)
    author = SimpleNamespace(bot=False, id=7, display_name="小明")
    channel = SimpleNamespace(id=20)

    async def convert(text: str) -> Any:
        message = SimpleNamespace(
            content=text,
            guild=guild,
            author=author,
            channel=channel,
            attachments=[],
            reference=None,
        )
        return await to_inbound(message, await settings.prefixes(GUILD))  # type: ignore[arg-type]

    asked = await convert("metaai 今天天氣")
    assert asked is not None and asked.text == "今天天氣"
    assert await convert("&問 你好") is None


async def test_modal_rejects_invalid_prefix(settings: ServerSettings) -> None:
    modal = PrefixModal(ServerPanel(settings, GUILD, ("&",)))
    modal.prefixes._value = "meta ai"
    interaction = FakeInteraction()
    await modal.on_submit(interaction)  # type: ignore[arg-type]
    assert "沒有儲存" in (interaction.response.sent[0][0] or "")
    assert await settings.prefixes(GUILD) == ("&",)


async def test_reset_returns_to_default(settings: ServerSettings) -> None:
    await settings.set_prefixes(GUILD, ["$ai"], actor_id=5)
    view = ServerPanel(settings, GUILD, await settings.prefixes(GUILD))
    view.render()
    await view._reset(FakeInteraction())  # type: ignore[arg-type]
    assert await settings.prefixes(GUILD) == ("&",)
    assert view.prefixes == ("&",)


async def test_reply_channels_page(settings: ServerSettings) -> None:
    view = ServerPanel(settings, GUILD, ("&",))
    view.page = view.panel.page("reply", "guild_admin") or view.page
    assert within_limits(view.render())
    assert "沒有，任何頻道 @bot 都不會回答" in dumped(view)

    interaction = FakeInteraction()
    interaction.data = {"values": ["10", "11"]}  # type: ignore[attr-defined]
    await view._pick_channels(interaction)  # type: ignore[arg-type]
    assert await settings.reply_channels(GUILD) == (10, 11)
    assert "<#10>、<#11>" in dumped(interaction.response.edited[0])


async def test_mention_hint_toggle(settings: ServerSettings) -> None:
    assert await settings.mention_hint(GUILD) is True
    view = ServerPanel(settings, GUILD, ("&",))
    view.page = view.panel.page("reply", "guild_admin") or view.page
    assert within_limits(view.render())
    assert "30 秒後自動刪除的提示" in dumped(view)

    interaction = FakeInteraction()
    await view._toggle_hint(interaction)  # type: ignore[arg-type]
    assert await settings.mention_hint(GUILD) is False
    assert within_limits(interaction.response.edited[0])
    assert "提示已關閉" in dumped(interaction.response.edited[0])
    assert "其他頻道的提示：關" in dumped(interaction.response.edited[0])


async def test_approver_page(settings: ServerSettings) -> None:
    """「核准」頁：選本人 / Developer 直接存；角色要先選角色（#279）。"""
    view = ServerPanel(settings, GUILD, ("&",))
    view.page = view.panel.page("approver", "guild_admin") or view.page
    assert within_limits(view.render())
    assert "提問的人自己" in dumped(view)

    # 還沒有角色時選「有指定角色的人」：提示先選角色，不存
    pick = FakeInteraction()
    pick.data = {"values": ["role"]}  # type: ignore[attr-defined]
    await view._pick_approver(pick)  # type: ignore[arg-type]
    assert pick.response.sent[0][0] == "請在下面的選單選一個角色。"
    assert await settings.approver(GUILD) == ("self", None)

    role = FakeInteraction()
    role.data = {"values": ["77"]}  # type: ignore[attr-defined]
    await view._pick_role(role)  # type: ignore[arg-type]
    assert await settings.approver(GUILD) == ("role", 77)
    assert "<@&77>" in dumped(role.response.edited[0])

    dev = FakeInteraction()
    dev.data = {"values": ["developer"]}  # type: ignore[attr-defined]
    await view._pick_approver(dev)  # type: ignore[arg-type]
    assert await settings.approver(GUILD) == ("developer", None)
    assert within_limits(dev.response.edited[0])


async def test_approver_page_checks_permission(settings: ServerSettings) -> None:
    view = ServerPanel(settings, GUILD, ("&",))
    interaction = FakeInteraction(manage_guild=False)
    assert not await view.interaction_check(interaction)  # type: ignore[arg-type]
    assert interaction.response.sent[0][0] == DENIED


async def test_guild_tool_overrides(
    settings: ServerSettings, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    """伺服器把工具設成要核准：只影響這個伺服器；全域要求的伺服器關不掉（#279 PR C2b）。"""
    from shield_ai.adapters.discord.features import ApprovalOverrides
    from shield_ai.control.approval import LayeredApproval
    from shield_ai.control.flags import LayeredFlags
    from shield_ai.storage.flags import FlagRepo
    from shield_ai.tools.base import Risk

    repo = FlagRepo(db_sessions)
    overrides = ApprovalOverrides(LayeredFlags(repo, defaults={}), repo)
    view = ServerPanel(settings, GUILD, ("&",), overrides=overrides)
    view.page = view.panel.page("approver", "guild_admin") or view.page
    assert within_limits(view.render())

    [search] = [
        c for c in view.walk_children() if getattr(c, "custom_id", "").endswith("approve_search")
    ]
    await search.callback(FakeInteraction())
    policy = LayeredApproval(repo)
    kwargs: dict[str, Any] = {"channel_id": 6, "user_id": 1}
    assert await policy.required("web_search", Risk.READ_EXTERNAL, guild_id=GUILD, **kwargs)
    assert not await policy.required("web_search", Risk.READ_EXTERNAL, guild_id=31, **kwargs)
    assert view.required["search"] is True

    # 全域要求的：伺服器這層刪掉自己的設定，仍然要核准
    await overrides.set(view_feature("links"), "global", 0, True, actor_id=9)
    await overrides.set(view_feature("links"), "guild", GUILD, False, actor_id=5)
    assert await policy.required("fetch_url", Risk.READ_EXTERNAL, guild_id=GUILD, **kwargs)


def view_feature(key: str) -> Any:
    from shield_ai.adapters.discord.features import ADMIN_FEATURES

    return next(f for f in ADMIN_FEATURES if f.key == key)
