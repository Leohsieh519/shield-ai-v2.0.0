"""`/伺服器設定`：伺服器管理員的面板（docs/11-user-flows.md §1.1、§1.6，#133）。

- 限「管理伺服器」權限：指令預設只讓有這個權限的人看到，按鈕與 Modal 也再檢查一次
  （伺服器可以在整合設定裡把指令開放給別人）。
- 「前綴」頁：最多 3 個自訂前綴，可以選擇是否保留預設的 `&`（11 §1.1）。
  `guild_settings.prefixes` 存的是這個伺服器**實際可用的全部前綴**，空的就是 `&`。
- 「@回覆頻道」頁：在選定的頻道裡 `@Shield AI 內容` 等同 `&問 內容`（11 §1.4，`mention.py`）；
  也可以關掉其他頻道的 D17 提示，關掉後其他頻道 @bot 不回應（11 §1.2，#140）。
- 「核准」頁：誰能按核准卡（02 §3.3、#279）：觸發者本人（預設）、有指定角色的人、
  只限 Developer。伺服器端的檢查在 `app/approvals.py`。也可以把某些工具設成在這個伺服器
  要先核准（`require_approval:<工具>` 的 `guild` 層；全域要求的這裡取消不了）。
- 「技能」頁：查看與下架這個伺服器核准的 Skill（`skill_review.py`，#322）；
  核准、拒絕只有 Developer 可以，在 `/admin`（#651）。
- 「伺服器資料」頁：寫給 bot 看的群規、活動、常見問題（`server_info.py`，#734）。
- 「伺服器人設」頁：bot 在這個伺服器的名字、個性與語氣（`server_persona.py`，#734）。
- 每則伺服器訊息都要查前綴，所以 `ServerSettings` 把設定快取在記憶體；bot 是單一程序，
  寫入時順便更新快取即可。
"""

import unicodedata
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.features import ADMIN_FEATURES, ApprovalOverrides, Feature
from shield_ai.adapters.discord.inbound import DEFAULT_PREFIXES
from shield_ai.adapters.discord.server_info import InfoPage
from shield_ai.adapters.discord.server_persona import PersonaPage
from shield_ai.adapters.discord.skill_review import (
    manager_of,
    open_share,
    server_text,
    share_select,
)
from shield_ai.adapters.discord.ui import panel
from shield_ai.skills import UserSkills
from shield_ai.storage.audit import Change
from shield_ai.storage.guild_settings import GuildConfig, GuildSettingsRepo
from shield_ai.storage.skill_shares import Share

PANEL = "server"
PREFIX_PAGE = "prefix"
REPLY_PAGE = "reply"
APPROVER_PAGE = "approver"
SKILLS_PAGE = "skills"
INFO_PAGE = "info"
PERSONA_PAGE = "persona"
APPROVERS = {
    "self": ("提問的人自己", "👤"),
    "role": ("有指定角色的人", "🎭"),
    "developer": ("只限 Developer", "🛠️"),
}
MAX_REPLY_CHANNELS = 25
"""頻道選單一次最多選 25 個。"""
MAX_PREFIXES = 3
MAX_PREFIX_LEN = 12
FORBIDDEN_START = ("/", "@", "#", "<")
POPULAR_PREFIXES = frozenset({"!", "?", ".", "$", "-", "+", ";", ">", "%", "~", "p!", "m!"})
"""其他熱門 bot 常用的前綴：設定成一樣時提醒，但仍然可以設定（11 §1.1）。"""
DENIED = "⛔ 只有有「管理伺服器」權限的人可以使用 /伺服器設定。"


def prefix_error(prefix: str) -> str | None:
    """不符合 11 §1.1 的限制時回傳原因。"""
    if not 1 <= len(prefix) <= MAX_PREFIX_LEN:
        return f"`{prefix}` 的長度要在 1–{MAX_PREFIX_LEN} 字之間"
    if any(ch.isspace() for ch in prefix):
        return f"`{prefix}` 不能包含空白"
    if unicodedata.normalize("NFKC", prefix).startswith(FORBIDDEN_START):
        return f"`{prefix}` 不能以 `/`、`@`、`#`、`<` 開頭"
    return None


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def parse_prefixes(text: str, *, keep_default: bool) -> tuple[list[str], list[str]]:
    """Modal 的輸入（一行一個）→ `(要存的前綴, 錯誤)`。全形 / 大小寫相同的視為重複。"""
    custom: list[str] = []
    errors: list[str] = []
    seen = {_fold(p) for p in DEFAULT_PREFIXES}
    for line in text.splitlines():
        prefix = line.strip()
        if not prefix:
            continue
        if (error := prefix_error(prefix)) is not None:
            errors.append(error)
        elif _fold(prefix) not in seen:
            seen.add(_fold(prefix))
            custom.append(prefix)
    if len(custom) > MAX_PREFIXES:
        errors.append(f"自訂前綴最多 {MAX_PREFIXES} 個")
    if not custom:
        # 沒有自訂前綴就一定要有 `&`，不然沒有前綴可用
        return [], errors
    return ([*DEFAULT_PREFIXES, *custom] if keep_default else custom), errors


class ServerSettings:
    """伺服器設定的讀寫與快取。"""

    def __init__(
        self,
        repo: GuildSettingsRepo,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._clock = clock
        self._cache: dict[int, GuildConfig] = {}

    async def config(self, guild_id: int) -> GuildConfig:
        if guild_id not in self._cache:
            self._cache[guild_id] = await self._repo.get(guild_id)
        return self._cache[guild_id]

    async def prefixes(self, guild_id: int | None) -> tuple[str, ...]:
        """這裡可用的前綴；私訊只有預設前綴（11 §1.1）。"""
        if guild_id is None:
            return DEFAULT_PREFIXES
        return (await self.config(guild_id)).prefixes or DEFAULT_PREFIXES

    async def set_prefixes(self, guild_id: int, prefixes: Sequence[str], actor_id: int) -> None:
        change = Change(actor_id, "guild_prefixes", f"guild:{guild_id}", None)
        await self._repo.set_prefixes(guild_id, prefixes, change=change, now=self._clock())
        self._cache.pop(guild_id, None)

    async def reply_channels(self, guild_id: int) -> tuple[int, ...]:
        return (await self.config(guild_id)).reply_channels

    async def set_reply_channels(
        self, guild_id: int, channel_ids: Sequence[int], actor_id: int
    ) -> None:
        change = Change(actor_id, "guild_reply_channels", f"guild:{guild_id}", None)
        await self._repo.set_reply_channels(guild_id, channel_ids, change=change, now=self._clock())
        self._cache.pop(guild_id, None)

    async def mention_hint(self, guild_id: int) -> bool:
        return (await self.config(guild_id)).mention_hint

    async def set_mention_hint(self, guild_id: int, enabled: bool, actor_id: int) -> None:
        change = Change(actor_id, "guild_mention_hint", f"guild:{guild_id}", None)
        await self._repo.set_mention_hint(guild_id, enabled, change=change, now=self._clock())
        self._cache.pop(guild_id, None)

    async def approver(self, guild_id: int) -> tuple[str, int | None]:
        config = await self.config(guild_id)
        return config.approver, config.approver_role_id

    async def set_approver(
        self, guild_id: int, approver: str, role_id: int | None, actor_id: int
    ) -> None:
        change = Change(actor_id, "guild_approver", f"guild:{guild_id}", None)
        await self._repo.set_approver(guild_id, approver, role_id, change=change, now=self._clock())
        self._cache.pop(guild_id, None)

    async def set_persona(
        self, guild_id: int, persona: tuple[str, str] | None, actor_id: int
    ) -> None:
        change = Change(actor_id, "guild_persona", f"guild:{guild_id}", None)
        await self._repo.set_persona(guild_id, persona, change=change, now=self._clock())
        self._cache.pop(guild_id, None)


def can_manage(interaction: discord.Interaction) -> bool:
    return interaction.guild_id is not None and interaction.permissions.manage_guild


class _ManagersOnly:
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if can_manage(interaction):
            return True
        await interaction.response.send_message(DENIED, ephemeral=True)
        return False


def _shown(prefixes: Sequence[str]) -> str:
    return "、".join(f"`{p}`" for p in prefixes)


def prefix_text(prefixes: Sequence[str]) -> str:
    return "\n".join(
        [
            "## ⌨️ 前綴",
            f"目前的前綴：{_shown(prefixes)}",
            "",
            f"・最多 {MAX_PREFIXES} 個自訂前綴，例如 `metaai`、`$ai`、`hello!ai`；"
            "可以選擇是否保留 `&`",
            "・不分全形、半形與大小寫；字母或數字結尾的前綴，後面要接空格",
            f"・長度 1–{MAX_PREFIX_LEN} 字，不能有空白，不能以 `/`、`@`、`#`、`<` 開頭",
            "-# 私訊一律用預設的 `&`。",
        ]
    )


def reply_text(channels: Sequence[int], mention_hint: bool = True) -> str:
    shown = "、".join(f"<#{c}>" for c in channels) or "（沒有，任何頻道 @bot 都不會回答）"
    others = (
        "・其他頻道 @bot 時，會顯示一則 30 秒後自動刪除的提示，"
        "告訴成員怎麼問（同一個人在同一個頻道 24 小時只提示一次）"
        if mention_hint
        else "・其他頻道 @bot 時不回應（提示已關閉）"
    )
    return "\n".join(
        [
            "## 📣 @回覆頻道",
            f"開放的頻道：{shown}",
            "",
            "・在這些頻道裡 `@Shield AI 內容` 等同於 `&問 內容`",
            "・單純 @ 不會觸發；回覆 bot 的回答卡在任何頻道都不用前綴，直接接續",
            others,
        ]
    )


def approver_text(approver: str, role_id: int | None) -> str:
    label, emoji = APPROVERS[approver]
    shown = f"{emoji} {label}" + (f"：<@&{role_id}>" if approver == "role" else "")
    return "\n".join(
        [
            "## 🛡️ 核准",
            f"目前誰能按核准卡：{shown}",
            "",
            "・Agent 要執行需要核准的工具時，回答卡下面會出現「允許 / 拒絕」",
            "・選「有指定角色的人」時，提問的人沒有這個角色也不能自己核准",
            "・下面亮起的工具，在這個伺服器使用前也要先核准（系統要求的這裡取消不了）",
            "-# 私訊、或 bot 不在的伺服器，一律由提問的人自己決定。",
        ]
    )


class ServerPanel(_ManagersOnly, panel.PanelView):
    """`/伺服器設定` 面板，各頁列在 `SERVER_PANEL`。"""

    def __init__(
        self,
        settings: ServerSettings,
        guild_id: int,
        prefixes: Sequence[str],
        reply_channels: Sequence[int] = (),
        mention_hint: bool = True,
        approver: tuple[str, int | None] = ("self", None),
        overrides: ApprovalOverrides | None = None,
        required: dict[str, bool] | None = None,
        skills: UserSkills | None = None,
        info: InfoPage | None = None,
        persona: PersonaPage | None = None,
    ) -> None:
        super().__init__(SERVER_PANEL, "guild_admin")
        self.settings, self.guild_id = settings, guild_id
        self.prefixes = tuple(prefixes)
        self.reply_channels = tuple(reply_channels)
        self.mention_hint = mention_hint
        self.approver, self.approver_role_id = approver
        self.overrides = overrides
        self.required = required or {}
        """這個伺服器要求核准的工具類別（`ApprovalOverrides.required`）。"""
        self.skills = skills
        self.info, self.persona = info, persona
        self.pending = 0
        """這個伺服器等待 Developer 審核的有幾個。"""
        self.approved: list[Share] = []

    async def load_skills(self) -> None:
        """讀「技能」頁的資料；開面板與每次處理完之後都要重新讀。"""
        if self.skills is not None:
            self.pending = len(await self.skills.pending(self.guild_id))
            self.approved = await self.skills.approved(self.guild_id)

    def skills_page(self) -> list[ui.Item["ServerPanel"]]:
        reload = ui.Button["ServerPanel"](
            label="重新整理", emoji="🔄", custom_id=self.custom_id("reload")
        )
        reload.callback = self._reload_skills  # type: ignore[method-assign]
        items: list[ui.Item[ServerPanel]] = [
            ui.TextDisplay(server_text(self.pending, len(self.approved)))
        ]
        if self.approved:
            items.append(
                share_select(
                    self.custom_id("approved"),
                    "查看已核准的技能…",
                    self.approved,
                    self._open_share,
                )
            )
        return [*items, ui.ActionRow(reload)]

    async def _reload_skills(self, interaction: discord.Interaction) -> None:
        await self.load_skills()
        await interaction.response.edit_message(view=self.render())

    async def _open_share(self, interaction: discord.Interaction, share_id: int) -> None:
        assert self.skills is not None  # 沒有 skills 時不會有選單

        async def changed() -> None:
            await self.load_skills()
            await self.refresh()

        # 只從已核准的裡面找：等待中的只有 Developer 能處理（#651）
        approved = await self.skills.approved(self.guild_id)
        share = next((s for s in approved if s.id == share_id), None)
        await open_share(interaction, self.skills, share, manager_of(self.guild_id), changed)

    def approver_page(self) -> list[ui.Item["ServerPanel"]]:
        mode = ui.Select["ServerPanel"](
            custom_id=self.custom_id("approver"),
            options=[
                discord.SelectOption(
                    label=label, emoji=emoji, value=value, default=value == self.approver
                )
                for value, (label, emoji) in APPROVERS.items()
            ],
        )
        mode.callback = self._pick_approver  # type: ignore[method-assign]
        role = ui.RoleSelect["ServerPanel"](
            custom_id=self.custom_id("approver_role"),
            placeholder="選擇核准的角色（選了就改成「有指定角色的人」）…",
            default_values=[discord.Object(id=self.approver_role_id)]
            if self.approver_role_id is not None
            else [],
        )
        role.callback = self._pick_role  # type: ignore[method-assign]
        items: list[ui.Item[ServerPanel]] = [
            ui.TextDisplay(approver_text(self.approver, self.approver_role_id)),
            ui.ActionRow(mode),
            ui.ActionRow(role),
        ]
        if self.overrides is not None:
            buttons = [self._override_button(f) for f in ADMIN_FEATURES]
            for i in range(0, len(buttons), 4):
                items.append(ui.ActionRow(*buttons[i : i + 4]))
        return items

    def _override_button(self, feature: Feature) -> ui.Button["ServerPanel"]:
        on = self.required.get(feature.key, False)
        button = ui.Button["ServerPanel"](
            label=feature.label,
            emoji=feature.emoji,
            custom_id=self.custom_id(f"approve_{feature.key}"),
            style=discord.ButtonStyle.danger if on else discord.ButtonStyle.secondary,
        )

        async def toggle(interaction: discord.Interaction) -> None:
            assert self.overrides is not None  # 沒有 overrides 時不會有按鈕
            await self.overrides.set(
                feature, "guild", self.guild_id, not on, actor_id=interaction.user.id
            )
            self.required = await self.overrides.required("guild", self.guild_id)
            await interaction.response.edit_message(view=self.render())

        button.callback = toggle  # type: ignore[method-assign]
        return button

    async def _save_approver(
        self, interaction: discord.Interaction, approver: str, role_id: int | None
    ) -> None:
        await self.settings.set_approver(self.guild_id, approver, role_id, interaction.user.id)
        self.approver, self.approver_role_id = await self.settings.approver(self.guild_id)
        await interaction.response.edit_message(view=self.render())

    async def _pick_approver(self, interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        value = next(iter(data.get("values") or []), "self")
        if value not in APPROVERS:
            value = "self"
        if value == "role" and self.approver_role_id is None:
            await interaction.response.send_message("請在下面的選單選一個角色。", ephemeral=True)
            return
        await self._save_approver(interaction, value, self.approver_role_id)

    async def _pick_role(self, interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        values = data.get("values") or []
        if not values:
            await interaction.response.edit_message(view=self.render())
            return
        await self._save_approver(interaction, "role", int(values[0]))

    def reply_page(self) -> list[ui.Item["ServerPanel"]]:
        pick = ui.ChannelSelect["ServerPanel"](
            custom_id=self.custom_id("channels"),
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            placeholder="選擇開放 @ 回覆的頻道…",
            min_values=0,
            max_values=MAX_REPLY_CHANNELS,
            default_values=[discord.Object(id=c) for c in self.reply_channels],
        )
        pick.callback = self._pick_channels  # type: ignore[method-assign]
        hint = ui.Button["ServerPanel"](
            label="其他頻道的提示：開" if self.mention_hint else "其他頻道的提示：關",
            emoji="💡",
            style=discord.ButtonStyle.success
            if self.mention_hint
            else discord.ButtonStyle.secondary,
            custom_id=self.custom_id("hint"),
        )
        hint.callback = self._toggle_hint  # type: ignore[method-assign]
        return [
            ui.TextDisplay(reply_text(self.reply_channels, self.mention_hint)),
            ui.ActionRow(pick),
            ui.ActionRow(hint),
        ]

    async def _toggle_hint(self, interaction: discord.Interaction) -> None:
        await self.settings.set_mention_hint(
            self.guild_id, not self.mention_hint, interaction.user.id
        )
        self.mention_hint = await self.settings.mention_hint(self.guild_id)
        await interaction.response.edit_message(view=self.render())

    async def _pick_channels(self, interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        channel_ids = [int(v) for v in data.get("values") or []]
        await self.settings.set_reply_channels(self.guild_id, channel_ids, interaction.user.id)
        self.reply_channels = await self.settings.reply_channels(self.guild_id)
        await interaction.response.edit_message(view=self.render())

    def prefix_page(self) -> list[ui.Item["ServerPanel"]]:
        edit = ui.Button["ServerPanel"](
            label="設定前綴", emoji="✏️", custom_id=self.custom_id("edit")
        )
        edit.callback = self._edit  # type: ignore[method-assign]
        reset = ui.Button["ServerPanel"](
            label="改回預設",
            emoji="↩️",
            custom_id=self.custom_id("reset"),
            disabled=self.prefixes == DEFAULT_PREFIXES,
        )
        reset.callback = self._reset  # type: ignore[method-assign]
        return [ui.TextDisplay(prefix_text(self.prefixes)), ui.ActionRow(edit, reset)]

    async def save(self, interaction: discord.Interaction, prefixes: Sequence[str]) -> None:
        await self.settings.set_prefixes(self.guild_id, prefixes, interaction.user.id)
        self.prefixes = await self.settings.prefixes(self.guild_id)

    async def _edit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(PrefixModal(self))

    async def _reset(self, interaction: discord.Interaction) -> None:
        await self.save(interaction, [])
        await interaction.response.edit_message(view=self.render())


def _prefix_page(view: ServerPanel) -> Sequence[ui.Item[Any]]:
    return view.prefix_page()


def _reply_page(view: ServerPanel) -> Sequence[ui.Item[Any]]:
    return view.reply_page()


def _approver_page(view: ServerPanel) -> Sequence[ui.Item[Any]]:
    return view.approver_page()


def _skills_page(view: ServerPanel) -> Sequence[ui.Item[Any]]:
    return view.skills_page()


def _info_page(view: ServerPanel) -> Sequence[ui.Item[Any]]:
    assert view.info is not None  # 只有測試會省略，省略時不開這一頁
    return view.info.items(view)


def _persona_page(view: ServerPanel) -> Sequence[ui.Item[Any]]:
    assert view.persona is not None  # 和 `info` 一樣
    return view.persona.items(view)


SERVER_PANEL = panel.Panel[ServerPanel](
    PANEL,
    (
        panel.Page(PREFIX_PAGE, "前綴", "⌨️", lambda role: True, _prefix_page),
        panel.Page(REPLY_PAGE, "@回覆頻道", "📣", lambda role: True, _reply_page),
        panel.Page(APPROVER_PAGE, "核准", "🛡️", lambda role: True, _approver_page),
        panel.Page(SKILLS_PAGE, "技能", "🧩", lambda role: True, _skills_page),
        panel.Page(INFO_PAGE, "伺服器資料", "🏠", lambda role: True, _info_page),
        panel.Page(PERSONA_PAGE, "伺服器人設", "🎨", lambda role: True, _persona_page),
    ),
)


class PrefixModal(_ManagersOnly, ui.Modal, title="設定前綴"):
    def __init__(self, view: ServerPanel) -> None:
        super().__init__()
        self._view = view
        custom = [p for p in view.prefixes if p not in DEFAULT_PREFIXES]
        self.prefixes: ui.TextInput[PrefixModal] = ui.TextInput(
            label=f"自訂前綴（一行一個，最多 {MAX_PREFIXES} 個）",
            style=discord.TextStyle.paragraph,
            placeholder="metaai\n$ai",
            default="\n".join(custom) or None,
            required=False,
            max_length=(MAX_PREFIX_LEN + 1) * MAX_PREFIXES + 10,
        )
        keep = all(p in view.prefixes for p in DEFAULT_PREFIXES)
        self.keep: ui.Select[PrefixModal] = ui.Select(
            custom_id="server:keep_default",
            options=[
                discord.SelectOption(label="保留 &（建議）", value="yes", default=keep),
                discord.SelectOption(label="不保留，只用自訂前綴", value="no", default=not keep),
            ],
        )
        self.add_item(self.prefixes)
        self.add_item(ui.Label(text="預設前綴 &", component=self.keep))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        keep = (self.keep.values or ["yes"])[0] == "yes"
        prefixes, errors = parse_prefixes(self.prefixes.value, keep_default=keep)
        if errors:
            await interaction.response.send_message(
                "沒有儲存：\n" + "\n".join(f"・{e}" for e in errors), ephemeral=True
            )
            return
        await self._view.save(interaction, prefixes)
        await interaction.response.edit_message(view=self._view.render())
        popular = [p for p in prefixes if _fold(p) in POPULAR_PREFIXES]
        if popular:
            await interaction.followup.send(
                f"⚠️ {_shown(popular)} 和其他熱門 bot 的前綴相同，可能會同時觸發好幾個 bot。",
                ephemeral=True,
            )


def make_server_command(
    settings: ServerSettings,
    overrides: ApprovalOverrides | None = None,
    skills: UserSkills | None = None,
    info: Callable[[int], InfoPage] | None = None,
    persona: Callable[[], PersonaPage] | None = None,
) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("server", zh_TW="伺服器設定"),
        description="伺服器管理員：自訂前綴、@回覆頻道、核准者、技能、伺服器資料與人設",
    )
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def server(interaction: discord.Interaction) -> None:
        if interaction.guild_id is None or not can_manage(interaction):
            await interaction.response.send_message(DENIED, ephemeral=True)
            return
        guild_id = interaction.guild_id
        view = ServerPanel(
            settings,
            guild_id,
            await settings.prefixes(guild_id),
            await settings.reply_channels(guild_id),
            await settings.mention_hint(guild_id),
            await settings.approver(guild_id),
            overrides,
            await overrides.required("guild", guild_id) if overrides else None,
            skills,
            info(guild_id) if info is not None else None,
            persona() if persona is not None else None,
        )
        await view.load_skills()
        if view.info is not None:
            await view.info.load()
        if view.persona is not None:
            await view.persona.load(view)
        view.origin = interaction
        await interaction.response.send_message(view=view.render(), ephemeral=True)

    return server
