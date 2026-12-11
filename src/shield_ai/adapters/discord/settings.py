"""`/設定` 個人化設定面板與「⚙️ 快速設定」（docs/10-memory-personalization.md §3，D21，#135）。

- `/設定`：ephemeral 多頁面板（`ui/panel.py`），變更立即寫進 Profile，下一回合就套用。
  每一頁都有「↺ 恢復預設」。目前有 👤 基本、💬 回答（含自訂指令）、🤖 模型與助理、🧰 功能、
  🧠 記憶、🔒 隱私；通知分頁在 #135 的後續 PR 加上。
- 🔒 隱私的「刪除我的所有資料」要再按一次確認（二次確認，10 §3）。
- 自訂指令會帶進每一回合的 context，存之前先經過內容審查；審查無法使用時不存（fail-closed）。
- `&設定`：前綴指令不能回 ephemeral，先回一顆「🔒 開啟（只有你看得到）」（07 §10）。
- 第一次使用的引導區塊上的「⚙️ 快速設定」：只問稱呼、城市、回答長度三項（10 §3、11 §3.1）。
  按的人改的是自己的設定。

按鈕用 `DynamicItem` 依 `custom_id` 樣式比對註冊，bot 重啟後舊訊息上的按鈕也能按（07 §8）。
"""

import io
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.features import (
    FEATURES,
    Feature,
    FeatureState,
    load_features,
    set_feature,
)
from shield_ai.adapters.discord.ui import ids, panel, theme
from shield_ai.control.flags import LayeredFlags
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import (
    ANSWER,
    BASIC,
    DEFAULT_LANGUAGE,
    LANGUAGES,
    LENGTHS,
    MAX_CUSTOM,
    MAX_RETENTION_DAYS,
    MAX_TEXT,
    MEMORY,
    PRIVACY,
    RETENTION,
    TONES,
    Profile,
    ProfileStore,
    retention_days,
    starts_incognito,
)
from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.storage.userdata import UserDataRepo

PANEL = "settings"
OPEN = "settings"
"""`&設定` 的「🔒 開啟」按鈕的動作名稱（`sa:1:settings:settings:`）。"""
SETUP = "setup"
"""引導區塊「⚙️ 快速設定」的動作名稱（`sa:1:setup:settings:`）。"""
SETUP_LABEL = "快速設定"
SETUP_EMOJI = "⚙️"

SettingsOpener = Callable[[discord.Interaction], Awaitable[None]]
"""開啟按的人自己的 `/設定` 面板（ephemeral）。"""
Opener = Callable[[discord.Interaction], Awaitable[None]]
"""從面板開另一個 ephemeral 面板（`/模型`、`/記憶`）。"""
Screen = Callable[[str], Awaitable[str | None]]
"""自訂指令的內容審查：不能存時回傳原因。"""

OPEN_PROMPT = "⚙️ 設定面板只有你看得到，按下面的按鈕開啟。"
UNSET = "預設"
BAD_TIMEZONE = "看不懂這個時區，請用像 `Asia/Taipei` 這樣的寫法。"
SAVED = "✅ 已儲存，下一次回答就會套用。其他設定（語氣、表情符號…）可以用 `/設定` 調整。"
CUSTOM_BLOCKED = "⚠️ 自訂指令不符合使用規範，沒有儲存。"
CUSTOM_UNAVAILABLE = "內容審查暫時無法使用，自訂指令沒有儲存，請稍後再試。"
EMOJI = {"on": "可以使用", "off": "不要使用"}
CITE = {"on": "附上", "off": "不用附"}
EXPORT_NAME = "shield-ai-my-data.json"
DELETE_CONFIRM = (
    "⚠️ **確定要刪除你的所有資料嗎？** 記憶、對話紀錄、設定都會刪除，不能復原。\n"
    "-# 用量與審查紀錄不含你寫的內容，為了配額與防濫用會保留。"
)
DELETED = "✅ 已刪除你的所有資料。"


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


def make_screen(moderator: Moderator | None) -> Screen:
    """沒有審查器（只限本機開發）時不審查，和回答的審查一致。"""

    async def screen(text: str) -> str | None:
        if moderator is None or not text.strip():
            return None
        try:
            verdict = await moderator.check(text)
        except ModerationUnavailable:
            return CUSTOM_UNAVAILABLE
        return CUSTOM_BLOCKED if verdict.action is Action.BLOCK else None

    return screen


class CustomModal(ui.Modal, title="自訂指令"):
    def __init__(self, view: "SettingsPanel") -> None:
        super().__init__()
        self._view = view
        profile = view.profile
        self.about: ui.TextInput[CustomModal] = ui.TextInput(
            label="希望 AI 知道的關於你的事",
            style=discord.TextStyle.paragraph,
            default=profile.custom_about or "",
            required=False,
            max_length=MAX_CUSTOM,
        )
        self.style: ui.TextInput[CustomModal] = ui.TextInput(
            label="希望 AI 怎麼回答",
            style=discord.TextStyle.paragraph,
            default=profile.custom_style or "",
            required=False,
            max_length=MAX_CUSTOM,
        )
        self.add_item(self.about)
        self.add_item(self.style)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        about = self.about.value.strip() or None
        style = self.style.value.strip() or None
        # 審查鏈換備援時可能超過 Discord 的 3 秒回應期限：先回應，審查完再更新面板
        await interaction.response.defer()
        refusal = await self._view.screen("\n\n".join(t for t in (about, style) if t))
        if refusal is not None:
            await interaction.followup.send(refusal, ephemeral=True)
            return
        await self._view.save(custom_about=about, custom_style=style)
        await interaction.edit_original_response(view=self._view.render())


def _basic(view: "SettingsPanel") -> list[ui.Item[Any]]:
    p = view.profile
    language = LANGUAGES[p.language or DEFAULT_LANGUAGE]
    edit = view.modal_button("edit", "編輯", "✏️", BasicModal)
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
                    f"・自訂指令：{'已設定' if p.custom_about or p.custom_style else UNSET}",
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
        ui.ActionRow(
            view.modal_button("custom", "自訂指令", "✏️", CustomModal), view.reset_button(ANSWER)
        ),
    ]


def _model(view: "SettingsPanel") -> list[ui.Item[Any]]:
    items: list[ui.Item[Any]] = [
        ui.TextDisplay(
            "## 🤖 模型與助理\n"
            "・預設模型：按下面的按鈕選擇（和 `/模型` 相同）\n"
            "-# 預設助理之後開放。"
        )
    ]
    if view.models is not None:
        items.append(ui.ActionRow(view.open_button("models", "選擇模型", "🧠", view.models)))
    return items


def _features(view: "SettingsPanel") -> list[ui.Item[Any]]:
    lines = ["## 🧰 功能", "關掉的功能，AI 回答你的時候就不會用。"]
    buttons: list[ui.Item[Any]] = []
    for state in view.features:
        f = state.feature
        if state.blocked is not None:
            lines.append(f"・{f.emoji} {f.label}：{state.blocked}")
        else:
            lines.append(f"・{f.emoji} {f.label}：{'開' if state.on else '關'}")
        buttons.append(view.feature_button(state))
    lines.append("-# 灰色的是伺服器或系統關掉的，這裡不能打開。設定套用到所有地方。")
    rows: list[ui.Item[Any]] = [ui.TextDisplay("\n".join(lines))]
    # 一列最多 5 顆按鈕
    for i in range(0, len(buttons), 4):
        rows.append(ui.ActionRow(*buttons[i : i + 4]))
    if view.features:
        rows.append(ui.ActionRow(view.feature_reset_button()))
    return rows


MEMORY_TOGGLES = (
    ("memory_enabled", "記憶", "關掉後不讀取也不寫入記憶"),
    ("auto_learn", "自動學習", "回答後自動記住對你有用的事"),
    ("use_in_public", "公開頻道使用記憶", "關掉後只在私訊使用記憶"),
)


def _memory(view: "SettingsPanel") -> list[ui.Item[Any]]:
    p = view.profile
    lines = ["## 🧠 記憶"]
    buttons: list[ui.Item[Any]] = []
    for name, label, hint in MEMORY_TOGGLES:
        on = getattr(p, name) is not False
        lines.append(f"・{label}：{'開' if on else '關'}\n-# {hint}")
        buttons.append(view.toggle_button(name, label, on))
    lines.append("-# 已經記住的事不會因為關掉而刪除；要刪除請開記憶面板。")
    actions: list[ui.Item[Any]] = []
    if view.memory is not None:
        actions.append(view.open_button("panel", "開啟記憶面板", "🧠", view.memory))
    actions.append(view.reset_button(MEMORY))
    return [ui.TextDisplay("\n".join(lines)), ui.ActionRow(*buttons), ui.ActionRow(*actions)]


PRIVACY_TOGGLES = (
    ("incognito_default", "預設無痕", "開啟後每次都是無痕，`/無痕` 可以暫時關掉", False),
    ("allow_quote", "允許被引用", "別人回覆我的訊息並下指令時，可以帶入我那則訊息（D16）", True),
)


def _privacy(view: "SettingsPanel") -> list[ui.Item[Any]]:
    if view.confirming:
        return [
            ui.TextDisplay(DELETE_CONFIRM),
            ui.ActionRow(view.delete_button(confirm=True), view.cancel_button()),
        ]
    p = view.profile
    days = retention_days(p)
    lines = ["## 🔒 隱私", f"・對話保留：{RETENTION.get(days, f'{days} 天')}"]
    buttons: list[ui.Item[Any]] = []
    for name, label, hint, default in PRIVACY_TOGGLES:
        value = getattr(p, name)
        on = default if value is None else value
        lines.append(f"・{label}：{'開' if on else '關'}\n-# {hint}")
        buttons.append(view.toggle_button(name, label, on))
    if view.notice:
        lines.append(view.notice)
    actions: list[ui.Item[Any]] = [view.reset_button(PRIVACY)]
    if view.userdata is not None:
        actions[:0] = [view.export_button(), view.delete_button(confirm=False)]
    return [
        ui.TextDisplay("\n".join(lines)),
        _select(
            view,
            "retention",
            "對話保留天數",
            {
                str(d): f"對話保留：{label}"
                for d, label in RETENTION.items()
                if d <= MAX_RETENTION_DAYS
            },
            str(days),
            lambda v: view.save(retention_days=int(v)),
        ),
        ui.ActionRow(*buttons),
        ui.ActionRow(*actions),
    ]


def _everyone(role: panel.Role) -> bool:
    return True


SETTINGS_PANEL: panel.Panel["SettingsPanel"] = panel.Panel(
    PANEL,
    (
        panel.Page("basic", "基本", "👤", _everyone, _basic),
        panel.Page("answer", "回答", "💬", _everyone, _answer),
        panel.Page("model", "模型與助理", "🤖", _everyone, _model),
        panel.Page("features", "功能", "🧰", _everyone, _features),
        panel.Page("memory", "記憶", "🧠", _everyone, _memory),
        panel.Page("privacy", "隱私", "🔒", _everyone, _privacy),
    ),
)


class SettingsPanel(panel.PanelView):
    """按的人自己的設定；每次變更都直接寫進 DB。"""

    def __init__(
        self,
        profiles: ProfileStore,
        user_id: int,
        profile: Profile,
        *,
        screen: Screen | None = None,
        models: Opener | None = None,
        memory: Opener | None = None,
        flags: LayeredFlags | None = None,
        place: tuple[int | None, int | None] = (None, None),
        userdata: UserDataRepo | None = None,
        incognito: Incognito | None = None,
    ) -> None:
        """`flags` 是 None 時「🧰 功能」頁沒有按鈕；`place` 是 `(guild_id, channel_id)`；
        `userdata` 是 None 時「🔒 隱私」頁沒有匯出 / 刪除；改了預設無痕時同步到 `incognito`。"""
        super().__init__(SETTINGS_PANEL, "user")
        self._profiles, self._user_id = profiles, user_id
        self.profile = profile
        self._screen = screen or make_screen(None)
        self.models, self.memory = models, memory
        self._flags, self._place = flags, place
        self.features: list[FeatureState] = []
        self.userdata, self._incognito = userdata, incognito
        self.confirming = False
        self.notice = ""

    async def load_features(self) -> None:
        if self._flags is None:
            return
        guild_id, channel_id = self._place
        self.features = await load_features(
            self._flags, self._user_id, guild_id=guild_id, channel_id=channel_id
        )

    async def _set_features(self, features: tuple[Feature, ...], on: bool) -> None:
        assert self._flags is not None  # 沒有 flags 時不會有按鈕
        for feature in features:
            await set_feature(self._flags, self._user_id, feature, on)
        await self.load_features()

    def feature_button(self, state: FeatureState) -> ui.Button[Any]:
        f = state.feature
        button = ui.Button[SettingsPanel](
            label=f.label,
            emoji=f.emoji,
            custom_id=self.custom_id(f.key),
            style=discord.ButtonStyle.success if state.on else discord.ButtonStyle.secondary,
            disabled=state.blocked is not None,
        )

        async def toggle(interaction: discord.Interaction) -> None:
            if state.blocked is None:
                await self._set_features((f,), not state.on)
            await interaction.response.edit_message(view=self.render())

        button.callback = toggle  # type: ignore[method-assign]
        return button

    def feature_reset_button(self) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](
            label="恢復預設", emoji="↺", custom_id=self.custom_id("reset")
        )

        async def reset(interaction: discord.Interaction) -> None:
            await self._set_features(FEATURES, True)
            await interaction.response.edit_message(view=self.render())

        button.callback = reset  # type: ignore[method-assign]
        return button

    async def screen(self, text: str) -> str | None:
        return await self._screen(text)

    def modal_button(
        self, action: str, label: str, emoji: str, modal: Callable[["SettingsPanel"], ui.Modal]
    ) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](
            label=label,
            emoji=emoji,
            custom_id=self.custom_id(action),
            style=discord.ButtonStyle.primary,
        )

        async def open_modal(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(modal(self))

        button.callback = open_modal  # type: ignore[method-assign]
        return button

    def open_button(self, action: str, label: str, emoji: str, opener: Opener) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](
            label=label, emoji=emoji, custom_id=self.custom_id(action)
        )
        button.callback = opener  # type: ignore[method-assign,assignment]
        return button

    def toggle_button(self, name: str, label: str, on: bool) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](
            label=f"{label}：{'開' if on else '關'}",
            custom_id=self.custom_id(name),
            style=discord.ButtonStyle.success if on else discord.ButtonStyle.secondary,
        )

        async def toggle(interaction: discord.Interaction) -> None:
            await self.save(**{name: not on})
            await interaction.response.edit_message(view=self.render())

        button.callback = toggle  # type: ignore[method-assign]
        return button

    async def save(self, **values: Any) -> None:
        self.profile = await self._profiles.update(self._user_id, **values)
        self._sync_incognito(values)

    def _sync_incognito(self, names: Any) -> None:
        if self._incognito is not None and {"incognito_default", "retention_days"} & set(names):
            self._incognito.set_default(self._user_id, starts_incognito(self.profile))

    def export_button(self) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](
            label="匯出我的所有資料", emoji="📤", custom_id=self.custom_id("export")
        )

        async def export(interaction: discord.Interaction) -> None:
            assert self.userdata is not None  # 沒有 userdata 時不會有按鈕
            data = await self.userdata.export(self._user_id)
            raw = json.dumps(data, ensure_ascii=False, indent=2).encode()
            await interaction.response.send_message(
                file=discord.File(io.BytesIO(raw), EXPORT_NAME), ephemeral=True
            )

        button.callback = export  # type: ignore[method-assign]
        return button

    def delete_button(self, *, confirm: bool) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](
            label="確定刪除" if confirm else "刪除我的所有資料",
            emoji="🗑",
            custom_id=self.custom_id("delete-yes" if confirm else "delete"),
            style=discord.ButtonStyle.danger,
        )

        async def delete(interaction: discord.Interaction) -> None:
            if confirm:
                assert self.userdata is not None
                await self.userdata.delete(self._user_id)
                self.profile = Profile()
                self._sync_incognito(PRIVACY)
                self.notice = DELETED
            self.confirming = not confirm
            await interaction.response.edit_message(view=self.render())

        button.callback = delete  # type: ignore[method-assign]
        return button

    def cancel_button(self) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](label="取消", custom_id=self.custom_id("cancel"))

        async def cancel(interaction: discord.Interaction) -> None:
            self.confirming = False
            await interaction.response.edit_message(view=self.render())

        button.callback = cancel  # type: ignore[method-assign]
        return button

    def reset_button(self, names: tuple[str, ...]) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](
            label="恢復預設", emoji="↺", custom_id=self.custom_id("reset")
        )

        async def reset(interaction: discord.Interaction) -> None:
            self.profile = await self._profiles.reset(self._user_id, names)
            self._sync_incognito(names)
            await interaction.response.edit_message(view=self.render())

        button.callback = reset  # type: ignore[method-assign]
        return button


def make_settings_opener(
    profiles: ProfileStore,
    *,
    screen: Screen | None = None,
    models: Opener | None = None,
    memory: Opener | None = None,
    flags: LayeredFlags | None = None,
    userdata: UserDataRepo | None = None,
    incognito: Incognito | None = None,
) -> SettingsOpener:
    """`screen` 審查自訂指令；`models`、`memory` 開 `/模型`、`/記憶`（沒有就不放按鈕）；
    `flags` 是「🧰 功能」頁讀寫的分層旗標；`userdata`、`incognito` 給「🔒 隱私」頁。"""

    async def open_settings(interaction: discord.Interaction) -> None:
        user_id = interaction.user.id
        profile = await profiles.get(user_id)
        view = SettingsPanel(
            profiles,
            user_id,
            profile,
            screen=screen,
            models=models,
            memory=memory,
            flags=flags,
            place=(interaction.guild_id, interaction.channel_id),
            userdata=userdata,
            incognito=incognito,
        )
        await view.load_features()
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
