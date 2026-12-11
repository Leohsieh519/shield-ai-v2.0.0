"""`/設定` 個人化設定面板與「⚙️ 快速設定」（docs/10-memory-personalization.md §3，D21，#135）。

- `/設定`：ephemeral 多頁面板（`ui/panel.py`），變更立即寫進 Profile，下一回合就套用。
  每一頁都有「↺ 恢復預設」。目前有 👤 基本、💬 回答兩頁，其他分頁在 #135 的後續 PR 加上。
- `&設定`：前綴指令不能回 ephemeral，先回一顆「🔒 開啟（只有你看得到）」（07 §10）。
- 第一次使用的引導區塊上的「⚙️ 快速設定」：只問稱呼、城市、回答長度三項（10 §3、11 §3.1）。
  按的人改的是自己的設定。

按鈕用 `DynamicItem` 依 `custom_id` 樣式比對註冊，bot 重啟後舊訊息上的按鈕也能按（07 §8）。
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.ui import ids, panel, theme
from shield_ai.memory.profile import (
    ANSWER,
    BASIC,
    DEFAULT_LANGUAGE,
    LANGUAGES,
    LENGTHS,
    MAX_TEXT,
    TONES,
    Profile,
    ProfileStore,
)

PANEL = "settings"
OPEN = "settings"
"""`&設定` 的「🔒 開啟」按鈕的動作名稱（`sa:1:settings:settings:`）。"""
SETUP = "setup"
"""引導區塊「⚙️ 快速設定」的動作名稱（`sa:1:setup:settings:`）。"""
SETUP_LABEL = "快速設定"
SETUP_EMOJI = "⚙️"

SettingsOpener = Callable[[discord.Interaction], Awaitable[None]]
"""開啟按的人自己的 `/設定` 面板（ephemeral）。"""

OPEN_PROMPT = "⚙️ 設定面板只有你看得到，按下面的按鈕開啟。"
UNSET = "預設"
BAD_TIMEZONE = "看不懂這個時區，請用像 `Asia/Taipei` 這樣的寫法。"
SAVED = "✅ 已儲存，下一次回答就會套用。其他設定（語氣、表情符號…）可以用 `/設定` 調整。"
EMOJI = {"on": "可以使用", "off": "不要使用"}
CITE = {"on": "附上", "off": "不用附"}


def _show(value: str | None) -> str:
    return discord.utils.escape_markdown(value) if value else UNSET


def _flag(value: bool | None, names: dict[str, str]) -> str:
    return UNSET if value is None else names["on" if value else "off"]


def _optional(text: str) -> str | None:
    return " ".join(text.split())[:MAX_TEXT] or None


def _valid_timezone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def _select(
    view: "SettingsPanel",
    action: str,
    placeholder: str,
    options: dict[str, str],
    current: str | None,
    save: Callable[[str], Awaitable[None]],
) -> ui.ActionRow[Any]:
    select = ui.Select[SettingsPanel](
        placeholder=placeholder,
        custom_id=view.custom_id(action),
        options=[
            discord.SelectOption(label=label, value=value, default=value == current)
            for value, label in options.items()
        ],
    )

    async def chosen(interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        value = str((data.get("values") or [""])[0])
        # 選項是固定的；對不上（例如被偽造的值）就不改
        if value in options:
            await save(value)
        await interaction.response.edit_message(view=view.render())

    select.callback = chosen  # type: ignore[method-assign]
    return ui.ActionRow(select)


def _on_off(value: bool | None) -> str | None:
    return None if value is None else ("on" if value else "off")


class BasicModal(ui.Modal, title="基本設定"):
    def __init__(self, view: "SettingsPanel") -> None:
        super().__init__()
        self._view = view
        profile = view.profile
        self.name: ui.TextInput[BasicModal] = ui.TextInput(
            label="稱呼（留白 = 用 Discord 名稱）",
            default=profile.display_name or "",
            required=False,
            max_length=MAX_TEXT,
        )
        self.city: ui.TextInput[BasicModal] = ui.TextInput(
            label="所在城市（查天氣的預設地點）",
            default=profile.city or "",
            required=False,
            max_length=MAX_TEXT,
        )
        self.timezone: ui.TextInput[BasicModal] = ui.TextInput(
            label="時區（例如 Asia/Taipei；留白 = 台灣時間）",
            default=profile.timezone or "",
            required=False,
            max_length=MAX_TEXT,
        )
        for item in (self.name, self.city, self.timezone):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        timezone = _optional(self.timezone.value)
        if timezone is not None and not _valid_timezone(timezone):
            await interaction.response.send_message(BAD_TIMEZONE, ephemeral=True)
            return
        await self._view.save(
            display_name=_optional(self.name.value),
            city=_optional(self.city.value),
            timezone=timezone,
        )
        await interaction.response.edit_message(view=self._view.render())


def _basic(view: "SettingsPanel") -> list[ui.Item[Any]]:
    p = view.profile
    language = LANGUAGES[p.language or DEFAULT_LANGUAGE]
    edit = ui.Button[SettingsPanel](
        label="編輯", emoji="✏️", custom_id=view.custom_id("edit"), style=discord.ButtonStyle.primary
    )

    async def open_modal(interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(BasicModal(view))

    edit.callback = open_modal  # type: ignore[method-assign]
    return [
        ui.TextDisplay(
            "\n".join(
                [
                    "## 👤 基本",
                    f"・稱呼：{_show(p.display_name)}",
                    f"・所在城市：{_show(p.city)}",
                    f"・時區：{_show(p.timezone)}",
                    f"・語言：{language}",
                ]
            )
        ),
        _select(
            view,
            "lang",
            "回答語言",
            LANGUAGES,
            p.language or DEFAULT_LANGUAGE,
            lambda v: view.save(language=None if v == DEFAULT_LANGUAGE else v),
        ),
        ui.ActionRow(edit, view.reset_button(BASIC)),
    ]


def _answer(view: "SettingsPanel") -> list[ui.Item[Any]]:
    p = view.profile
    return [
        ui.TextDisplay(
            "\n".join(
                [
                    "## 💬 回答",
                    f"・語氣：{TONES.get(p.tone or '', UNSET)}",
                    f"・長度：{LENGTHS.get(p.length or '', UNSET)}",
                    f"・表情符號：{_flag(p.emoji, EMOJI)}",
                    f"・附上來源：{_flag(p.cite_sources, CITE)}",
                    "-# 對話中臨時要求（例如「這題寫詳細一點」）時，以那次的要求為準。",
                ]
            )
        ),
        _select(view, "tone", "語氣", TONES, p.tone, lambda v: view.save(tone=v)),
        _select(view, "length", "長度", LENGTHS, p.length, lambda v: view.save(length=v)),
        _select(
            view,
            "emoji",
            "表情符號",
            {k: f"表情符號：{v}" for k, v in EMOJI.items()},
            _on_off(p.emoji),
            lambda v: view.save(emoji=v == "on"),
        ),
        _select(
            view,
            "cite",
            "附上來源",
            {k: f"來源：{v}" for k, v in CITE.items()},
            _on_off(p.cite_sources),
            lambda v: view.save(cite_sources=v == "on"),
        ),
        ui.ActionRow(view.reset_button(ANSWER)),
    ]


def _everyone(role: panel.Role) -> bool:
    return True


SETTINGS_PANEL: panel.Panel["SettingsPanel"] = panel.Panel(
    PANEL,
    (
        panel.Page("basic", "基本", "👤", _everyone, _basic),
        panel.Page("answer", "回答", "💬", _everyone, _answer),
    ),
)


class SettingsPanel(panel.PanelView):
    """按的人自己的設定；每次變更都直接寫進 DB。"""

    def __init__(self, profiles: ProfileStore, user_id: int, profile: Profile) -> None:
        super().__init__(SETTINGS_PANEL, "user")
        self._profiles, self._user_id = profiles, user_id
        self.profile = profile

    async def save(self, **values: Any) -> None:
        self.profile = await self._profiles.update(self._user_id, **values)

    def reset_button(self, names: tuple[str, ...]) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](
            label="恢復預設", emoji="↺", custom_id=self.custom_id("reset")
        )

        async def reset(interaction: discord.Interaction) -> None:
            self.profile = await self._profiles.reset(self._user_id, names)
            await interaction.response.edit_message(view=self.render())

        button.callback = reset  # type: ignore[method-assign]
        return button


def make_settings_opener(profiles: ProfileStore) -> SettingsOpener:
    async def open_settings(interaction: discord.Interaction) -> None:
        user_id = interaction.user.id
        view = SettingsPanel(profiles, user_id, await profiles.get(user_id))
        view.origin = interaction
        await interaction.response.send_message(view=view.render(), ephemeral=True)

    return open_settings


def open_custom_id() -> str:
    return ids.encode(OPEN, PANEL)


def open_prompt() -> ui.LayoutView:
    """`&設定` 的回覆：按下去開啟按的人自己的面板（別人按到也只看到自己的）。"""
    button = ui.Button[ui.LayoutView](
        style=discord.ButtonStyle.primary,
        label=theme.OPEN_PRIVATE_LABEL,
        emoji=theme.OPEN_PRIVATE_EMOJI,
        custom_id=open_custom_id(),
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(ui.TextDisplay(OPEN_PROMPT), ui.ActionRow(button)))
    return view


_OPEN_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(OPEN))


def make_open_button(open_settings: SettingsOpener) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class OpenSettingsButton(ui.DynamicItem[ui.Button[Any]], template=_OPEN_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(
                ui.Button(
                    label=theme.OPEN_PRIVATE_LABEL,
                    emoji=theme.OPEN_PRIVATE_EMOJI,
                    custom_id=custom_id,
                )
            )
            parsed = ids.decode(custom_id)
            # template 已保證格式正確
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "OpenSettingsButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            await open_settings(interaction)

    return OpenSettingsButton


def make_settings_command(open_settings: SettingsOpener) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("settings", zh_TW="設定"), description="個人化設定：稱呼、城市、回答風格"
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def settings(interaction: discord.Interaction) -> None:
        await open_settings(interaction)

    return settings


# ── 第一次使用的「⚙️ 快速設定」 ──


def setup_custom_id() -> str:
    return ids.encode(SETUP, PANEL)


class QuickSetupModal(ui.Modal, title="快速設定"):
    """稱呼、城市、回答長度（10 §3）；其他用預設值，之後可以在 `/設定` 改。"""

    def __init__(self, profiles: ProfileStore, profile: Profile) -> None:
        super().__init__()
        self._profiles = profiles
        self.name: ui.TextInput[QuickSetupModal] = ui.TextInput(
            label="怎麼稱呼你？（留白 = 用 Discord 名稱）",
            default=profile.display_name or "",
            required=False,
            max_length=MAX_TEXT,
        )
        self.city: ui.TextInput[QuickSetupModal] = ui.TextInput(
            label="你在哪個城市？（查天氣的預設地點）",
            default=profile.city or "",
            required=False,
            max_length=MAX_TEXT,
        )
        self.length: ui.Select[QuickSetupModal] = ui.Select(
            required=False,
            options=[
                discord.SelectOption(label=label, value=value, default=value == profile.length)
                for value, label in LENGTHS.items()
            ],
        )
        self.add_item(self.name)
        self.add_item(self.city)
        self.add_item(ui.Label(text="回答長度", component=self.length))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        length = self.length.values[0] if self.length.values else None
        await self._profiles.update(
            interaction.user.id,
            display_name=_optional(self.name.value),
            city=_optional(self.city.value),
            length=length if length in LENGTHS else None,
        )
        await interaction.response.send_message(SAVED, ephemeral=True)


_SETUP_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(SETUP))


def make_setup_button(profiles: ProfileStore) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class QuickSetupButton(ui.DynamicItem[ui.Button[Any]], template=_SETUP_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Button(label=SETUP_LABEL, emoji=SETUP_EMOJI, custom_id=custom_id))
            parsed = ids.decode(custom_id)
            # template 已保證格式正確
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "QuickSetupButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            # 按的人改自己的設定：別人的卡片上按到也只改到自己的
            profile = await profiles.get(interaction.user.id)
            await interaction.response.send_modal(QuickSetupModal(profiles, profile))

    return QuickSetupButton
