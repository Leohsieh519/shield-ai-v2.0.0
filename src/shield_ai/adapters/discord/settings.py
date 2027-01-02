"""`/設定` 個人化設定面板與「⚙️ 快速設定」（docs/10-memory-personalization.md §3，D21，#135）。

- `/設定`：ephemeral 多頁面板（`ui/panel.py`），變更立即寫進 Profile，下一回合就套用。
  每一頁都有「🔄 恢復預設」。目前有 👤 基本、💬 回答（含自訂提示詞）、🤖 模型與助理、🧰 功能、
  🧠 記憶、🔔 通知、🔒 隱私（匯出 / 刪除我的所有資料，刪除要二次確認）。
  在伺服器裡開的面板，👤 基本、💬 回答可以切到「只套用在這個伺服器」（D21）。
- 自訂提示詞會帶進每一回合的 context，存之前先經過內容審查；審查無法使用時不存（fail-closed）。
  擋下與警告和一般輸入一樣寫入審查事件（`target=input`，#138）。
- `&設定`：前綴指令不能回 ephemeral，先回一顆「🔒 開啟（只有你看得到）」（07 §10）。
- 第一次使用的引導區塊上的「⚙️ 快速設定」：只問稱呼、城市、回答長度三項（10 §3、11 §3.1）。
  按的人改的是自己的設定。

按鈕用 `DynamicItem` 依 `custom_id` 樣式比對註冊，bot 重啟後舊訊息上的按鈕也能按（07 §8）。
"""

import asyncio
import io
import json
import re
import zipfile
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.features import (
    FEATURES,
    PROACTIVE,
    ApprovalOverrides,
    Feature,
    FeatureState,
    load_features,
    set_feature,
)
from shield_ai.adapters.discord.ui import ids, panel, theme
from shield_ai.control.flags import LayeredFlags
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.privacy import UserData
from shield_ai.memory.profile import (
    ANSWER,
    BASIC,
    DEFAULT_EFFORT,
    DEFAULT_LANGUAGE,
    DEFAULT_NOTIFY,
    DEGREES,
    EFFORTS,
    GUILD,
    LANGUAGES,
    LENGTHS,
    MAX_CUSTOM,
    MAX_TEXT,
    MEMORY,
    NOTIFY,
    PRIVACY,
    QUIET_HOURS,
    RETENTION_CHOICES,
    STYLES,
    Profile,
    ProfileStore,
    keeps_history,
)
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.saved_text import screen_saved_text
from shield_ai.safety.moderation.violations import (
    ViolationLog,
)

PANEL = "settings"
OPEN = "settings"
"""`&設定` 的「🔒 開啟」按鈕的動作名稱（`sa:1:settings:settings:`）。"""
SETUP = "setup"
"""引導區塊「⚙️ 快速設定」的動作名稱（`sa:1:setup:settings:`）。"""
SETUP_LABEL = "快速設定"
SETUP_EMOJI = "⚙️"


class AssistantsPage(Protocol):
    """「🤖 模型與助理」頁的助理（`assistants.AssistantsEntry`）。"""

    async def using(self, interaction: discord.Interaction) -> str | None:
        """這裡目前用的助理；沒有開放時是 None。"""
        ...

    async def open(
        self, interaction: discord.Interaction, changed: Callable[[], Awaitable[None]]
    ) -> None:
        """開助理面板；`changed` 在換了助理、修改或刪除之後呼叫。"""
        ...


SettingsOpener = Callable[[discord.Interaction], Awaitable[None]]
"""開啟按的人自己的 `/設定` 面板（ephemeral）。"""
Opener = Callable[[discord.Interaction], Awaitable[None]]
"""從面板開另一個 ephemeral 面板（`/模型`、`/記憶`）。"""
Screen = Callable[[discord.Interaction, str], Awaitable[str | None]]
"""要長期保存的文字的內容審查：不能存時回傳原因。"""

OPEN_PROMPT = "⚙️ 設定面板只有你看得到，按下面的按鈕開啟。"
UNSET = "預設"
DEFAULT = "default"
"""選單裡「預設」的值：存成沒設定（None）。"""
BAD_TIMEZONE = "看不懂這個時區，請用像 `Asia/Taipei` 這樣的寫法。"
SAVED = "✅ 已儲存，下一次回答就會套用。其他設定（風格、長度…）可以用 `/設定` 調整。"
TEXT_BLOCKED = "⚠️ {what}不符合使用規範，沒有儲存。"
TEXT_UNAVAILABLE = "內容審查暫時無法使用，{what}沒有儲存，請稍後再試。"
GUILD_MARK = "（這個伺服器）"
GUILD_NOTE = (
    "-# 🏠 正在設定只套用在這個伺服器的稱呼與回答風格，沒設定的沿用全部地方；"
    "私訊永遠用全部地方的設定。語言、城市、時區、關於你的事、思考強度一律套用到全部地方。"
)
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
    hints: dict[str, str] | None = None,
) -> ui.ActionRow[Any]:
    select = ui.Select[SettingsPanel](
        placeholder=placeholder,
        custom_id=view.custom_id(action),
        options=[
            discord.SelectOption(
                label=label,
                value=value,
                description=(hints or {}).get(value),
                default=value == current,
            )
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


def make_screen(
    moderator: Moderator | None,
    violations: ViolationLog | None = None,
    what: str = "自訂提示詞",
) -> Screen:
    """`what` 是給使用者看的名稱。沒有審查器（只限本機開發）時不審查，和回答的審查一致。"""

    async def screen(interaction: discord.Interaction, text: str) -> str | None:
        if not text.strip():
            return None
        return await screen_saved_text(
            moderator,
            violations,
            text,
            user_id=interaction.user.id,
            guild_id=interaction.guild_id,
            # 面板的 Modal 一定是從某個頻道開的；Discord 型別上可以是 None
            channel_id=interaction.channel_id or 0,
            blocked=TEXT_BLOCKED.format(what=what),
            unavailable=TEXT_UNAVAILABLE.format(what=what),
        )

    return screen


class CustomModal(ui.Modal, title="自訂提示詞"):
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
        text = "\n\n".join(t for t in (about, style) if t)
        refusal = await self._view.screen(interaction, text)
        if refusal is not None:
            await interaction.followup.send(refusal, ephemeral=True)
            return
        await self._view.save(custom_about=about, custom_style=style)
        await interaction.edit_original_response(view=self._view.render())


class DegreesModal(ui.Modal, title="調整程度"):
    """親切度、熱情、標題與清單、表情符號，各選「少、預設、多」（#597）。"""

    def __init__(self, view: "SettingsPanel") -> None:
        super().__init__()
        self._view = view
        self.selects: dict[str, ui.Select[DegreesModal]] = {}
        for name, degree in DEGREES.items():
            current = _on_off(getattr(view.profile, name)) or DEFAULT
            labels = {"off": degree.less_label, DEFAULT: UNSET, "on": "多"}
            select: ui.Select[DegreesModal] = ui.Select(
                options=[
                    discord.SelectOption(label=label, value=value, default=value == current)
                    for value, label in labels.items()
                ]
            )
            self.selects[name] = select
            self.add_item(ui.Label(text=degree.label, component=select))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        chosen = {
            name: {"off": False, "on": True}.get(select.values[0])
            for name, select in self.selects.items()
        }
        # 只存改過的：切到「只套用在這個伺服器」時，沿用全部地方的值不能寫成伺服器的設定
        changed = {n: v for n, v in chosen.items() if v != getattr(self._view.profile, n)}
        if changed:
            await self._view.save(**changed)
        await interaction.response.edit_message(view=self._view.render())


def _basic(view: "SettingsPanel") -> list[ui.Item[Any]]:
    p = view.profile
    language = LANGUAGES[p.language or DEFAULT_LANGUAGE]
    edit = view.modal_button("edit", "編輯", "✏️", BasicModal)
    return [
        ui.TextDisplay(
            "\n".join(
                [
                    "## 👤 基本",
                    *view.scope_note(),
                    f"・稱呼：{_show(p.display_name)}{view.here('display_name')}",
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
        ui.ActionRow(edit, *view.scope_button(), view.reset_button(BASIC)),
    ]


def _effort_line(view: "SettingsPanel") -> list[str]:
    if view.reasoning not in ("always", "toggle"):
        return []
    label = EFFORTS.get(view.profile.reasoning_effort or DEFAULT_EFFORT, EFFORTS[DEFAULT_EFFORT])
    if view.profile.reasoning_effort == "off" and view.reasoning == "always":
        label = "關（目前的模型不能關，用「低」）"
    return [f"・思考強度：{label}（最高到「高」）"]


def _degrees(view: "SettingsPanel") -> str:
    """只寫調過的，例如「親切度多、表情符號不用」。"""
    shown = [
        f"{d.label}{'多' if value else d.less_label}{view.here(name)}"
        for name, d in DEGREES.items()
        if (value := getattr(view.profile, name)) is not None
    ]
    return "、".join(shown) or UNSET


def _answer(view: "SettingsPanel") -> list[ui.Item[Any]]:
    p = view.profile
    style = STYLES.get(p.tone or "")
    custom = "已設定" if p.custom_about or p.custom_style else "還沒設定"
    return [
        ui.TextDisplay(
            "\n".join(
                [
                    "## 💬 回答",
                    *view.scope_note(),
                    f"・風格：{style.label if style else UNSET}{view.here('tone')}",
                    f"・程度：{_degrees(view)}",
                    f"・長度：{LENGTHS.get(p.length or '', UNSET)}{view.here('length')}",
                    f"・附上來源：{_flag(p.cite_sources, CITE)}{view.here('cite_sources')}",
                    *_effort_line(view),
                    "-# 對話中臨時要求（例如「這題寫詳細一點」）時，以那次的要求為準。",
                ]
            )
        ),
        ui.Section(
            ui.TextDisplay(
                f"**✏️ 自訂提示詞**：{custom}{view.here('custom_style')}\n"
                "-# 用自己的話告訴 AI 你是誰、希望它怎麼回答。"
            ),
            accessory=view.modal_button("custom", "編輯", "✏️", CustomModal),
        ),
        _select(
            view,
            "tone",
            "風格",
            {DEFAULT: "風格：預設", **{k: f"風格：{s.label}" for k, s in STYLES.items()}},
            p.tone or DEFAULT,
            lambda v: view.save(tone=None if v == DEFAULT else v),
            {DEFAULT: "自然、清楚，會說明原因", **{k: s.hint for k, s in STYLES.items()}},
        ),
        _select(view, "length", "長度", LENGTHS, p.length, lambda v: view.save(length=v)),
        _select(
            view,
            "cite",
            "附上來源",
            {k: f"來源：{v}" for k, v in CITE.items()},
            _on_off(p.cite_sources),
            lambda v: view.save(cite_sources=v == "on"),
        ),
        *_effort(view),
        ui.ActionRow(
            view.modal_button("degrees", "調整程度", "🎚️", DegreesModal),
            *view.scope_button(),
            view.reset_button((*ANSWER, "reasoning_effort")),
        ),
    ]


EFFORT_NOTES = {"medium": "DeepSeek 會當成「高」"}
"""選單上照實標註（05 §7.1）。"""


def _effort(view: "SettingsPanel") -> list[ui.Item[Any]]:
    """思考強度（#115）：依目前模型的能力 `reasoning`，`none` 不顯示、`always` 沒有「關」。"""
    if view.reasoning not in ("always", "toggle"):
        return []
    choices = {
        k: f"思考強度：{v}" + (f"（{EFFORT_NOTES[k]}）" if k in EFFORT_NOTES else "")
        for k, v in EFFORTS.items()
        if not (k == "off" and view.reasoning == "always")
    }
    current = view.profile.reasoning_effort or DEFAULT_EFFORT
    return [
        _select(
            view,
            "effort",
            "思考強度",
            choices,
            current if current in choices else None,
            lambda v: view.save(reasoning_effort=None if v == DEFAULT_EFFORT else v),
        )
    ]


def _model(view: "SettingsPanel") -> list[ui.Item[Any]]:
    items: list[ui.Item[Any]] = [
        ui.TextDisplay(
            "## 🤖 模型與助理\n"
            "・預設模型：按下面的按鈕選擇（和 `/模型` 相同）"
            + ("" if view.assistant is None else f"\n・這裡目前使用的助理：**{view.assistant}**")
        )
    ]
    buttons: list[ui.Item[Any]] = []
    if view.models is not None:
        buttons.append(view.open_button("models", "選擇模型", "🧠", view.models))
    if view.assistant is not None:
        buttons.append(view.open_button("assistants", "選擇與管理助理", "🎭", view.open_assistants))
    if buttons:
        items.append(ui.ActionRow(*buttons))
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
    if view.write_confirm is not None:
        shown = "開" if view.write_confirm else "關"
        lines.append(f"・✍️ 產生檔案、生圖、記住或忘記這類會寫入的操作，執行前先問我：{shown}")
    lines.append("-# 灰色的是伺服器或系統關掉的，這裡不能打開。設定套用到所有地方。")
    rows: list[ui.Item[Any]] = [ui.TextDisplay("\n".join(lines))]
    # 一列最多 5 顆按鈕
    for i in range(0, len(buttons), 4):
        rows.append(ui.ActionRow(*buttons[i : i + 4]))
    if view.features:
        bottom: list[ui.Item[Any]] = [view.feature_reset_button()]
        if view.write_confirm is not None:
            bottom.insert(0, view.write_confirm_button())
        rows.append(ui.ActionRow(*bottom))
    return rows


EXPORT_FILENAME = "shield-ai-my-data.json"
EXPORTED = "📤 這是你的所有資料（JSON），只有你看得到。"
EXPORTED_ZIP = "📤 這是你的所有資料，只有你看得到。檔案比較大，壓縮成 zip，解開後是 JSON。"
CONFIRM_DELETE = (
    "## ⚠️ 確定要刪除你的所有資料嗎？\n"
    "會刪掉：記憶、所有對話與附件文字、設定（含只套用在伺服器的設定）、選的模型、關掉的功能。\n"
    "進行中的回答會先停止。\n"
    "**刪除後不能復原。**想先留一份，可以先按「匯出我的所有資料」。"
)
DELETED = "🗑 已刪除你的所有資料。之後再使用時會從頭開始。"
CANCELLED = "已取消，沒有刪除任何資料。"


OFF = "off"
NOTIFY_MODES = {"dm": "私訊我", "mention": "在頻道 @我", "card": "只更新卡片"}
"""值和 `app.notify` 一致（adapters 不 import app）。"""


def _notify(view: "SettingsPanel") -> list[ui.Item[Any]]:
    p = view.profile
    mode = p.notify_mode or DEFAULT_NOTIFY
    dm = p.allow_dm is not False
    lines = [
        "## 🔔 通知",
        f"・長任務完成時：{NOTIFY_MODES.get(mode, mode)}",
        "-# 長任務是我先列出計畫、分好幾步做的任務；一般問答只更新卡片。",
        f"・允許 bot 私訊我：{'開' if dm else '關'}",
        "-# 關掉後，回答超過 13 分鐘、需要改用私訊交給你時會直接停止；「私訊我」也不會送。",
    ]
    buttons: list[ui.Item[Any]] = [view.toggle_button("allow_dm", "允許私訊", dm)]
    quiet: list[ui.Item[Any]] = []
    if view.proactive is not None:
        shown = "開" if view.proactive.on else "關（全部暫停）"
        lines += [
            f"・提醒與排程：{shown}",
            "-# 結果都用私訊送。關掉後不執行、也不能建立新的，已經建立的會留著；"
            "個別暫停或刪除用 `/任務`。",
            f"・監看的勿擾時段：{QUIET_HOURS.get(p.quiet_hours or '', '不使用')}",
            "-# 這段時間不檢查，結束時再看有沒有變化；提醒與排程照設定的時間送。",
        ]
        quiet.append(
            _select(
                view,
                "quiet",
                "監看的勿擾時段",
                {OFF: "監看的勿擾時段：不使用"}
                | {k: f"監看的勿擾時段：{v}" for k, v in QUIET_HOURS.items()},
                p.quiet_hours or OFF,
                lambda v: view.save(quiet_hours=None if v == OFF else v),
            )
        )
        buttons.append(view.feature_button(view.proactive))
    return [
        ui.TextDisplay("\n".join(lines)),
        _select(
            view,
            "mode",
            "長任務完成時",
            {k: f"長任務完成時：{v}" for k, v in NOTIFY_MODES.items()},
            mode,
            lambda v: view.save(notify_mode=None if v == DEFAULT_NOTIFY else v),
        ),
        *quiet,
        ui.ActionRow(*buttons, view.reset_button(NOTIFY, (PROACTIVE,))),
    ]


def _privacy(view: "SettingsPanel") -> list[ui.Item[Any]]:
    p = view.profile
    days = "30" if p.retention_days is None else str(p.retention_days)
    quote = p.allow_quote is not False
    items: list[ui.Item[Any]] = [
        ui.TextDisplay(
            "## 🔒 隱私\n"
            f"・對話保留：{RETENTION_CHOICES.get(days, days)}\n"
            f"・預設開啟無痕：{'開' if p.incognito_default else '關'}"
            "（bot 重新啟動後也是無痕，可以用 `/無痕` 暫時關掉）\n"
            f"・別人回覆我的訊息時可以帶入：{'開' if quote else '關'}\n"
            "-# 只管你自己打的訊息。公開的回答卡任何人都能接著問，那一則問答會帶進他的對話"
            "（不含你的記憶與設定）；不想讓別人接著問，請在私訊使用。\n"
            "・匯出：下載一份 JSON，包含記憶、對話、設定\n"
            "・刪除：刪掉以上所有資料（會再確認一次）\n"
            "-# 用量與審查事件是營運需要的紀錄，不會刪除；審查留下的原文片段會一起刪掉。"
        ),
        _select(
            view,
            "retention",
            "對話保留",
            {k: f"對話保留：{v}" for k, v in RETENTION_CHOICES.items()},
            days,
            lambda v: view.save(retention_days=None if v == "30" else int(v)),
        ),
        ui.ActionRow(
            view.toggle_button("incognito_default", "預設無痕", bool(p.incognito_default)),
            view.toggle_button("allow_quote", "可以被引用", quote),
            view.reset_button(PRIVACY),
        ),
    ]
    if view.data is not None:
        export = ui.Button[SettingsPanel](
            label="匯出我的所有資料", emoji="📤", custom_id=view.custom_id("export")
        )
        export.callback = view.export  # type: ignore[method-assign]
        erase = ui.Button[SettingsPanel](
            label="刪除我的所有資料",
            emoji="🗑",
            custom_id=view.custom_id("delete"),
            style=discord.ButtonStyle.danger,
        )
        erase.callback = view.confirm_delete  # type: ignore[method-assign]
        items.append(ui.ActionRow(export, erase))
    return items


def _zipped(raw: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(EXPORT_FILENAME, raw)
    return buffer.getvalue()


def _done(text: str) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(ui.TextDisplay(text)))
    return view


StopTasks = Callable[[int], Awaitable[None]]
"""停止這位使用者進行中的回答，等它們停下來。"""


class ConfirmDelete(ui.LayoutView):
    """刪除我的所有資料的二次確認（ephemeral）。"""

    def __init__(
        self,
        data: UserData,
        user_id: int,
        incognito: Incognito | None = None,
        stop_tasks: StopTasks | None = None,
    ) -> None:
        super().__init__(timeout=panel.TIMEOUT_S)
        self._data, self._user_id, self._incognito = data, user_id, incognito
        self._stop_tasks = stop_tasks
        confirm = ui.Button[ConfirmDelete](
            label="確定刪除",
            emoji="🗑",
            style=discord.ButtonStyle.danger,
            custom_id=panel.encode(PANEL, "privacy", "confirm"),
        )
        cancel = ui.Button[ConfirmDelete](
            label="取消", custom_id=panel.encode(PANEL, "privacy", "cancel")
        )
        confirm.callback = self._confirm  # type: ignore[method-assign]
        cancel.callback = self._cancel  # type: ignore[method-assign]
        self.add_item(
            ui.Container(
                ui.TextDisplay(CONFIRM_DELETE),
                ui.ActionRow(confirm, cancel),
                accent_color=theme.RED,
            )
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        # 要先等進行中的回答與背景的記憶寫入結束：先回應，避免超過 Discord 的 3 秒期限
        await interaction.response.defer()
        if self._stop_tasks is not None:
            # 回答完成時會寫對話與記憶，不先停下來，剛刪掉的資料又會出現（#563）
            await self._stop_tasks(self._user_id)
        await self._data.delete(self._user_id)
        if self._incognito is not None:
            self._incognito.drop_default(self._user_id)
        await interaction.edit_original_response(view=_done(DELETED))
        self.stop()

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=_done(CANCELLED))
        self.stop()


MEMORY_TOGGLES = (
    ("memory_enabled", "記憶", "關掉後不讀取也不寫入記憶"),
    ("auto_learn", "自動學習", "回答後自動記住對你有用的事"),
    ("use_in_public", "公開頻道使用記憶", "關掉後只在私訊使用記憶"),
)


def _memory(view: "SettingsPanel") -> list[ui.Item[Any]]:
    p = view.profile
    lines = ["## 🧠 記憶"]
    if not keeps_history(p):
        lines.append("⚠️ 「🔒 隱私」的對話保留選了「不保存」：目前不讀取也不寫入記憶。")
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
        panel.Page("notify", "通知", "🔔", _everyone, _notify),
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
        overrides: ApprovalOverrides | None = None,
        place: tuple[int | None, int | None] = (None, None),
        data: UserData | None = None,
        incognito: Incognito | None = None,
        stop_tasks: StopTasks | None = None,
        reasoning: str = "none",
        assistants: AssistantsPage | None = None,
    ) -> None:
        """`flags` 是 None 時「🧰 功能」頁沒有按鈕；`place` 是 `(guild_id, channel_id)`；
        `reasoning` 是目前模型的能力 `reasoning`，決定「💬 回答」頁有沒有思考強度；
        `assistants` 是「🤖 模型與助理」頁的助理（#724）。"""
        super().__init__(SETTINGS_PANEL, "user")
        self._profiles, self._user_id = profiles, user_id
        self.profile = profile
        self._screen = screen or make_screen(None)
        self.models, self.memory = models, memory
        self._assistants = assistants
        self.assistant: str | None = None
        """這裡目前使用的助理；沒有開放時是 None，不顯示。"""
        self._flags, self._place = flags, place
        self._overrides = overrides
        self.features: list[FeatureState] = []
        self.proactive: FeatureState | None = None
        """提醒與排程（#586）；系統沒有開放時是 None，不顯示。"""
        self.write_confirm: bool | None = None
        """「寫入前先問我」（`require_approval:@write`，10 §3）；沒有 `overrides` 時是 None。"""
        self.data = data
        self._incognito = incognito
        self._stop_tasks = stop_tasks
        self.reasoning = reasoning
        self.guild_scope = False
        """👤 基本、💬 回答切到「只套用在這個伺服器」（只有在伺服器裡開的面板能切）。"""
        self.overridden: set[str] = set()

    async def export(self, interaction: discord.Interaction) -> None:
        assert self.data is not None  # 沒有 data 時不會有按鈕
        # 對話多的人要讀一陣子：先回應，避免超過 Discord 的 3 秒期限
        await interaction.response.defer(ephemeral=True, thinking=True)
        exported = await self.data.export(self._user_id)
        raw = json.dumps(exported, ensure_ascii=False, indent=2).encode()
        text, filename = EXPORTED, EXPORT_FILENAME
        if len(raw) > interaction.filesize_limit:
            # 附件文字多的人會超過 Discord 的上傳上限，整份傳不出去
            raw = await asyncio.to_thread(_zipped, raw)
            text, filename = EXPORTED_ZIP, f"{EXPORT_FILENAME}.zip"
        await interaction.followup.send(
            text, file=discord.File(io.BytesIO(raw), filename=filename), ephemeral=True
        )

    async def confirm_delete(self, interaction: discord.Interaction) -> None:
        assert self.data is not None
        await interaction.response.send_message(
            view=ConfirmDelete(self.data, self._user_id, self._incognito, self._stop_tasks),
            ephemeral=True,
        )

    async def load_assistant(self) -> None:
        if self._assistants is not None and self.origin is not None:
            self.assistant = await self._assistants.using(self.origin)

    async def open_assistants(self, interaction: discord.Interaction) -> None:
        assert self._assistants is not None  # 沒有 assistants 時不會有按鈕

        async def changed() -> None:
            await self.load_assistant()
            await self.refresh()

        await self._assistants.open(interaction, changed)

    async def load_features(self) -> None:
        if self._flags is None:
            return
        guild_id, channel_id = self._place
        self.features = await load_features(
            self._flags, self._user_id, guild_id=guild_id, channel_id=channel_id
        )
        # 在私訊執行，只看全域與使用者這兩層
        [proactive] = await load_features(
            self._flags, self._user_id, guild_id=None, channel_id=None, features=(PROACTIVE,)
        )
        self.proactive = proactive if proactive.blocked is None else None
        if self._overrides is not None:
            self.write_confirm = await self._overrides.write_confirm(self._user_id)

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

    def write_confirm_button(self) -> ui.Button[Any]:
        on = bool(self.write_confirm)
        button = ui.Button[SettingsPanel](
            label="寫入前先問我",
            emoji="✍️",
            custom_id=self.custom_id("write_confirm"),
            style=discord.ButtonStyle.success if on else discord.ButtonStyle.secondary,
        )

        async def toggle(interaction: discord.Interaction) -> None:
            assert self._overrides is not None  # 沒有 overrides 時不會有按鈕
            await self._overrides.set_write_confirm(self._user_id, not on)
            self.write_confirm = await self._overrides.write_confirm(self._user_id)
            await interaction.response.edit_message(view=self.render())

        button.callback = toggle  # type: ignore[method-assign]
        return button

    def feature_reset_button(self) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](
            label="恢復預設", emoji="🔄", custom_id=self.custom_id("reset")
        )

        async def reset(interaction: discord.Interaction) -> None:
            await self._set_features(FEATURES, True)
            await interaction.response.edit_message(view=self.render())

        button.callback = reset  # type: ignore[method-assign]
        return button

    async def screen(self, interaction: discord.Interaction, text: str) -> str | None:
        return await self._screen(interaction, text)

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
        """切到這個伺服器時，`GUILD` 的欄位寫進伺服器設定，其他的照樣寫全域。"""
        guild = {k: v for k, v in values.items() if k in GUILD} if self.guild_scope else {}
        rest = {k: v for k, v in values.items() if k not in guild}
        if rest:
            await self._profiles.update(self._user_id, **rest)
        if guild:
            assert self._place[0] is not None  # 只有在伺服器裡才能切換範圍
            await self._profiles.update_guild(self._user_id, self._place[0], **guild)
        await self.reload()
        self._sync_incognito(values)

    async def reload(self) -> None:
        guild_id = self._place[0] if self.guild_scope else None
        self.profile = await self._profiles.get(self._user_id, guild_id)
        self.overridden = (
            set(await self._profiles.overrides(self._user_id, guild_id)) if guild_id else set()
        )

    def here(self, name: str) -> str:
        """只套用在這個伺服器的欄位後面加註。"""
        return GUILD_MARK if name in self.overridden else ""

    def scope_note(self) -> list[str]:
        return [GUILD_NOTE] if self.guild_scope else []

    def scope_button(self) -> list[ui.Button[Any]]:
        """套用範圍的切換；私訊裡開的面板沒有（私訊永遠用全域設定）。"""
        if self._place[0] is None:
            return []
        button = ui.Button[SettingsPanel](
            label="只套用在這個伺服器" if self.guild_scope else "套用到全部地方",
            emoji="🏠" if self.guild_scope else "🌐",
            custom_id=self.custom_id("scope"),
            style=discord.ButtonStyle.success
            if self.guild_scope
            else discord.ButtonStyle.secondary,
        )

        async def switch(interaction: discord.Interaction) -> None:
            self.guild_scope = not self.guild_scope
            await self.reload()
            await interaction.response.edit_message(view=self.render())

        button.callback = switch  # type: ignore[method-assign]
        return [button]

    def _sync_incognito(self, values: dict[str, Any]) -> None:
        # 預設無痕只在啟動時讀 DB：改了要同步到記憶體裡的 `Incognito`
        if self._incognito is not None and "incognito_default" in values:
            self._incognito.set_default(self._user_id, bool(values["incognito_default"]))

    def reset_button(
        self, names: tuple[str, ...], features: tuple[Feature, ...] = ()
    ) -> ui.Button[Any]:
        button = ui.Button[SettingsPanel](
            label="恢復預設", emoji="🔄", custom_id=self.custom_id("reset")
        )

        async def reset(interaction: discord.Interaction) -> None:
            if self.guild_scope:
                # 只清掉這個伺服器的設定，回到沿用全部地方
                await self.save(**dict.fromkeys(n for n in names if n in GUILD))
            else:
                self.profile = await self._profiles.reset(self._user_id, names)
                self._sync_incognito(dict.fromkeys(names))
            if features and self._flags is not None:
                await self._set_features(features, True)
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
    overrides: ApprovalOverrides | None = None,
    data: UserData | None = None,
    incognito: Incognito | None = None,
    stop_tasks: StopTasks | None = None,
    reasoning: Callable[[int], Awaitable[str]] | None = None,
    assistants: AssistantsPage | None = None,
) -> SettingsOpener:
    """`screen` 審查自訂提示詞；`models`、`memory` 開 `/模型`、`/記憶`（沒有就不放按鈕）；
    `flags` 是「🧰 功能」頁讀寫的分層旗標；`data` 是「🔒 隱私」頁的匯出 / 刪除，
    `stop_tasks` 在刪除前停止進行中的回答；
    `reasoning` 查使用者目前模型的能力 `reasoning`（思考強度）；`assistants` 開助理面板。"""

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
            overrides=overrides,
            place=(interaction.guild_id, interaction.channel_id),
            data=data,
            incognito=incognito,
            stop_tasks=stop_tasks,
            reasoning=await reasoning(user_id) if reasoning else "none",
            assistants=assistants,
        )
        await view.load_features()
        view.origin = interaction
        await view.load_assistant()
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
