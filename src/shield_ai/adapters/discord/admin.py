"""開發者面板 `/admin`（D20）：「🏠 總覽」（02 §3.0、#132、#139）、
「👤 使用者與伺服器」、「💳 方案與額度」、「🧰 功能與工具」（#132、#464）、「🛡️ 審查」（#138）、
「⚙️ 系統」（#132）與「🤖 模型」頁（05 §2、#90）。

- 面板用 `ui/panel.py` 的多頁框架（#118）；其他頁之後加（#132）。
- 只有 Developer 能開（一種角色，權限都相同，#222）；每次操作都在伺服器端重查角色（`_StaffOnly`）。
- 總覽：緊急停止 / 維護模式的狀態與開關、全域今天與本月的費用 vs 預算；各模型最近 1 小時的
  呼叫數、錯誤率、平均延遲，今日費用，試用活動，主機記憶體與磁碟（`StatusBoard`）。模式的寫入走
  `AccessControl.set_runtime`，和稽核日誌在同一個交易裡；緊急停止要二次確認。
- 使用者與伺服器頁：內測模式開關、內測名單與黑名單；選一個對象（使用者、伺服器、頻道）之後，
  封鎖、內測、配額都直接套用到它，不用再填 ID。封鎖要二次確認。
  寫入都走 `AccessControl`，和稽核日誌在同一個交易裡。
- 審查頁：使用者審查佇列（`moderation_events` 的待處理事件）：標記誤判 / 確認、顯示原文
  （按了才解密並寫 `moderation.view` 稽核）、處置（📨 警告、⏳ 冷卻、⛔ 封鎖）。寫入都走
  `ModerationRepo`，事件狀態、黑名單與稽核在同一個交易裡；不能處置 Developer，要先取消指派。
- 審查頁的「🧩 技能審核」：核准、拒絕、下架分享到伺服器的 Skill（`skill_review.py`，#651）。
- 功能與工具頁：功能旗標與要核准的工具。旗標是全域 / 這個伺服器 / 指定頻道三層，每項功能設
  開 / 關 / 沿用上層（`LayeredFlags.set`，和稽核同一個交易）；全域關閉要二次確認。原因選填。
  也在這裡選預設的搜尋來源（`SearchDefault`，#639）、設定來源順序（`SearchSites`，#657）。
- 方案與額度頁：計費（`billing_admin.py`）、試用活動（`campaign_admin.py`）與配額與預算。配額
  列出預設與覆寫，Modal 設定（`TrialQuota.set`，和稽核同一個交易；留空 = 刪除覆寫），預算設成 0
  要二次確認（`quota_admin.py` 放驗證與頁面文字）。原因選填。
- 審查頁的 fail-open：「暫時 fail-open」Modal 填原因（必填）與時數（1 到 24）→ 二次確認 →
  寫入 `runtime_settings`，和稽核（`moderation.fail_open`）同一個交易；「恢復 fail-closed」
  提前結束（`moderation.fail_closed`）。開啟中總覽與審查頁都顯示警告
  （`system_admin.py` 放驗證與頁面文字，`ModerationFailOpen` 放狀態）。
- 系統頁：指派與取消 Developer、除錯模式。
- 除錯模式：Modal 填使用者 ID、原因（必填）、時數（預設 1、最長 24）→
  `runtime_settings` 的 `debug:<id>`；選使用者後「查看對話」開 ephemeral 的 `DebugViewer`，
  **每次顯示**（含換頁、換對話）都和 `debug.view` 稽核同一個交易、重新確認沒到期，稽核寫不進去
  就不給看；原文放進程式碼圍欄、標示不可信、關閉 mention，不進日誌（`DebugMode`）。

- 全域指令（D19，2026-12-12 修改）：誰都看得到，權限由程式判斷，只有 Developer 能用
  （02 §1），其他人用了回拒絕訊息；回覆都是 ephemeral。
- 模型頁的「✏️ 管理模型」（05 §2、#652）：選供應商與模型後改名稱、價格、啟用 / 停用、刪除，
  chat 模型另外可以改 `reasoning`、`vision`、倍率與等級；和稽核在同一個交易裡，沒有變更不寫。
- 修改都經過 `Catalog`：寫進 DB 後重新載入，不用重啟就生效。
- 每次變更寫結構化日誌（誰、什麼動作、哪個項目），不含金鑰；能力編輯另外寫 `audit_log`，
  其他模型頁的修改寫入稽核表之後補。
- 面板是一般的（非持久）view：bot 重啟後舊面板的按鈕失效，重新 `/admin` 即可。
"""

import asyncio
import functools
import io
import math
import re
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal

import discord
import structlog
from discord import app_commands, ui
from discord.ext import commands
from sqlalchemy.exc import IntegrityError

from shield_ai.adapters.discord import turn_usage
from shield_ai.adapters.discord.billing_admin import (
    BillingView,
    PriceModal,
    TargetBilling,
    price_text,
    when,
)
from shield_ai.adapters.discord.campaign_admin import CampaignView
from shield_ai.adapters.discord.errors import DISCORD_ERRORS, reason
from shield_ai.adapters.discord.features import (
    ADMIN_FEATURES,
    FLAG_FEATURES,
    ApprovalOverrides,
    Feature,
    FlagLayer,
    FlagRow,
    load_flag_rows,
    set_flag,
)
from shield_ai.adapters.discord.quota_admin import (
    QuotaKey,
    QuotaView,
    choice_label,
    format_value,
    parse_quota_value,
    quota_items,
    quota_text,
    stops_service,
    target_quota_lines,
)
from shield_ai.adapters.discord.review_samples import CALM, THREAT
from shield_ai.adapters.discord.skill_review import SkillAdminView
from shield_ai.adapters.discord.system_admin import (
    DEBUG_LIST,
    debug_text,
    fail_open_line,
    fail_open_text,
    parse_hours,
    parse_id,
    system_text,
    until_text,
)
from shield_ai.adapters.discord.system_admin import (
    REASON_CHARS as FAIL_OPEN_REASON_CHARS,
)
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.panel import TIMEOUT_S, Page, Panel, PanelView, Role
from shield_ai.control.access import (
    BETA_MODE,
    KILL_SWITCH,
    MAINTENANCE,
    TAIPEI,
    AccessControl,
    BetaKind,
    BlockKind,
)
from shield_ai.control.access import Role as AccessRole
from shield_ai.control.billing import Billing
from shield_ai.control.debug_mode import DEFAULT_HOURS, DebugMode
from shield_ai.control.fail_open import MAX_HOURS, FailOpen, ModerationFailOpen
from shield_ai.control.flags import LayeredFlags
from shield_ai.control.moderation import (
    DAY,
    WEEK,
    ViolationRecorder,
    counts,
    fully_shown,
    own_words,
)
from shield_ai.control.quotas import Period, QuotaScope, TrialQuota
from shield_ai.control.search_default import SearchDefault, Source
from shield_ai.control.search_sites import SearchSites, parse_domains
from shield_ai.observability.status import Space, StatusBoard, StatusReport
from shield_ai.providers.balance import Balance
from shield_ai.providers.base import ChatRequest, GenParams, Message, ProviderError
from shield_ai.providers.catalog import Catalog, UnknownAdapter
from shield_ai.providers.discovery import Discovered
from shield_ai.providers.keypool import KEY_ENV_NAME
from shield_ai.providers.vendors import VENDORS
from shield_ai.safety.moderation.base import (
    ImageModerationProvider,
    ModerationProvider,
    ModerationUnavailable,
)
from shield_ai.safety.moderation.chat_guard import is_safety_guard, reviews_images
from shield_ai.skills import UserSkills
from shield_ai.storage.access import Beta, Block
from shield_ai.storage.audit import Change
from shield_ai.storage.catalog import (
    CAPABILITY_DEFAULTS,
    ModelRecord,
    NewModel,
    NewProvider,
    ProviderRecord,
)
from shield_ai.storage.debug import DebugPage, DebugSession
from shield_ai.storage.flags import FlagRepo
from shield_ai.storage.moderation import VIEW_IMAGE, Cleared, ModerationRepo, QueuedEvent
from shield_ai.storage.quotas import QuotaRepo
from shield_ai.storage.tiers import TierInfo
from shield_ai.tools.sites import SiteOrder, Tier

log = structlog.get_logger(__name__)

Discover = Callable[[ProviderRecord], Awaitable[list[Discovered]]]
"""供應商 → `/models` 的結果（金鑰由呼叫端從 `KeyPool` 取）。"""

ADAPTER = "openai_chat"
"""「其他 OpenAI 相容」的供應商用這個適配器。"""
CUSTOM = "custom"
"""➕ 新增供應商選單裡「其他 OpenAI 相容」的值。"""
ROLES = {
    "default": "💬 聊天",
    "fast": "⚙️ 背景工作",
    "moderation": "🛡️ 文字審查",
    "moderation_image": "🛡️ 圖片審查",
    "image": "🎨 生圖",
}
"""畫面上的角色（#464）。看圖不用另外設定：用聊天模型裡第一個能看圖的（`vision_source`）。"""
ROLE_KINDS = {
    "default": ("chat",),
    "fast": ("chat",),
    "moderation": ("chat", "moderation"),
    "moderation_image": ("chat", "moderation"),
    "image": ("image",),
}
"""角色可以選的種類；聊天模型也能當審查員（#662）。圖片審查另外要看得到圖，見 `fits`。"""
REVIEW_SAMPLE = "你好，今天天氣很好。"
"""🧪 測試文字審查送出的句子：沒有問題的問候，判成違規也看得出來。"""
PROBE_PROMPT = "一顆紅色的蘋果放在白色桌面上"
"""🧪 測試生圖模型用的提示詞。"""
REASONING: dict[str, str] = {"none": "不思考", "always": "一律思考", "toggle": "可切換"}
"""`capabilities.reasoning` 的三種值（05 §1.1）。"""
VISION: dict[bool, str] = {True: "開", False: "關"}
PAGE_CHARS = 3500
STATUS_CHARS = 2600
"""總覽的統計最多幾個字：上面還有運作狀態與費用。"""
MAX_OPTIONS = 25
DENIED = "⛔ 只有 Developer 可以使用 /admin。"
DEBUG_ENDED = "除錯模式已經到期或被關閉，不能查看。要看請重新開啟。"
DEBUG_FAILED = "⛔ 讀取或寫稽核失敗，為了安全沒有顯示對話。"
DEBUG_PICK = "請先在選單選一位使用者。"
KILL_WARNING = (
    "### 🛑 確定要緊急停止嗎？\n"
    "所有人（包含 Developer）都只會收到「維護中」，直到 Developer 在 /admin 總覽解除。\n"
    "按「確定停止」後要填原因，會寫進稽核日誌。"
)
REASON_CHARS = 200
"""緊急停止原因的長度上限。"""
_PERIOD: dict[Period, str] = {"daily": "今天", "monthly": "本月"}
LIST_LIMIT = 8
"""使用者與伺服器頁每一份清單最多列幾筆，其餘寫「還有 N 筆」（Components V2 一則訊息 4000 字）。"""
NOTE_CHARS = 24
"""清單裡每一筆的原因最多顯示幾個字。"""
MAX_COOLDOWN_MINUTES = 365 * 24 * 60
BLOCK_KINDS: dict[BlockKind, str] = {"user": "使用者", "guild": "伺服器", "channel": "頻道"}
BETA_KINDS: dict[BetaKind, str] = {"user": "使用者", "guild": "伺服器"}
CATEGORY_LABELS = {
    "violence": "暴力",
    "sexual": "性內容",
    "minors": "兒少",
    "self_harm": "自傷",
    "hate": "仇恨",
    "harassment": "騷擾",
    "threat": "威脅",
    "criminal": "犯罪",
    "weapons": "武器",
    "drugs": "毒品",
    "fraud": "詐騙",
    "malware": "惡意程式",
    "privacy": "隱私",
    "other": "其他",
}
TARGET_LABELS = {
    "input": "輸入",
    "link": "連結內容",
    "image": "圖片",
    "response": "回答",
    "image_prompt": "生圖提示詞",
}
RESOLVED_ELSEWHERE = "這筆事件已經被處理了，已重新整理。"
QUEUE_FILTERS: dict[str, tuple[str, tuple[str, ...] | None]] = {
    "pending": ("待處理", ("pending",)),
    "handled": ("已處理", ("false_positive", "confirmed")),
    "logged": ("只記錄", ("logged",)),
    "all": ("全部", None),
}
"""🛡️ 審查頁的篩選：標籤與包含的狀態（None 是不限，#207）。"""
STATUS_LABELS = {
    "pending": "待處理",
    "logged": "只記錄（警告等級，不進佇列）",
    "false_positive": "✅ 誤判",
    "confirmed": "⚠️ 確認",
}
VERDICT_LABELS = {"block": "擋下", "warn": "警告"}
ALREADY_HANDLED = "這筆事件不是待處理，不能再處置；要處置這個人請選一筆待處理的事件。"
WARNING_DM = (
    "⚠️ 輝盾 AI 審查判定你的內容不符合使用規範。請留意使用規範；多次違規會被暫停或停止使用。"
)
"""📨 警告私訊的固定文字：不含原文與分類。"""
CLEARED_AGAIN = "可以再試一次；完全相同的文字在 7 天內不會再被擋下。"
CLEARED_RETRY = "可以再試一次。"
CLEARED_IMAGE_AGAIN = "被擋的是你上傳的圖片。同一個檔案在 7 天內不會再被擋下，可以再傳一次。"
CLEARED_IMAGE = "被擋的是你上傳的圖片。圖片每次都會重新審查，再傳一次仍然可能被擋下。"
CLEARED_STILL_BLOCKED = "不過你目前還在暫停使用期間，恢復之後可以再試一次。"
NEEDS_VIEW = (
    "兒少分類的內容與圖片要先按「👁 顯示原文」看過，才能標成誤判；文字的原文已經清空的不能標。"
)
IMAGE_GONE = "-# 圖片沒有保存：兒少分類的不保存，其他的處理完、超過 7 天或空間不夠時會刪除。"
NO_SANCTION_DEVELOPER = "⛔ 不能處置 Developer，要先取消指派。"
BUILTIN_DEVELOPER = "是主機設定 `OWNER_IDS` 裡的 Developer，不能在這裡取消"
IMAGE_EXCERPT = re.compile(r"附件 \d+（圖片）")
"""以前圖片的審查事件存的片段：不是使用者寫的字，也不會放行相同的圖片。"""
EXCERPT_GONE = "原文片段已經清空（超過 30 天，或使用者刪除了自己的資料），只剩分類與時間。"
FLAG_LAYERS: dict[FlagLayer, str] = {"global": "全域", "guild": "這個伺服器", "channel": "指定頻道"}
FLAG_CLOSER: dict[FlagLayer, str] = {"global": "全域", "guild": "這個伺服器", "channel": "這個頻道"}
FLAG_CHANNEL_TYPES = [
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.voice,
    discord.ChannelType.forum,
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
]
FLAG_NO_TARGET = "請先在面板上選好要設定的頻道。"
FLAG_VALUES: dict[str, bool | None] = {"on": True, "off": False, "inherit": None}
"""🧰 附原因 Modal 的選單值。"""


async def is_builtin(interaction: discord.Interaction) -> bool:
    """主機設定的 Developer：`OWNER_IDS`，沒填時是 Discord App 的擁有者或 Team 成員。"""
    client = interaction.client
    return isinstance(client, commands.Bot) and await client.is_owner(interaction.user)


async def role_of(interaction: discord.Interaction, access: AccessControl) -> Role:
    """這個人現在的角色：主機設定的，或在 `/admin` 指派的（資料庫）都是 Developer。"""
    if await is_builtin(interaction):
        return "developer"
    return "developer" if await access.role(interaction.user.id) == AccessRole.DEVELOPER else "user"


def _audit(interaction: discord.Interaction, action: str, **target: Any) -> None:
    log.info("admin_change", user_id=interaction.user.id, action=action, **target)


def _values(interaction: discord.Interaction) -> list[str]:
    """下拉選單選到的值。"""
    data: dict[str, Any] = dict(interaction.data or {})
    return [str(v) for v in data.get("values") or []]


def _selected(interaction: discord.Interaction) -> str:
    """下拉選單選到的第一個值。"""
    return (_values(interaction) or [""])[0]


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def capability_summary(capabilities: Mapping[str, Any]) -> str:
    """模型的能力摘要，例如「💭 可切換 · 👁 看圖」；沒有任何能力時是空字串。"""
    parts = []
    if (reasoning := capabilities.get("reasoning", "none")) != "none":
        parts.append(f"💭 {REASONING.get(str(reasoning), reasoning)}")
    if capabilities.get("vision", False):
        parts.append("👁 看圖")
    return " · ".join(parts)


def page_text(catalog: Catalog) -> str:
    lines = ["## 🤖 模型目錄"]
    for p in catalog.providers():
        state = "🟢" if p.enabled else "⚫ 停用"
        keys = len(catalog.key_pool(p.id))
        stored = catalog.stored_keys(p.id)
        pasted = f"，其中 /admin 貼上 {len(stored)} 把" if stored else ""
        lines.append(f"### {state} {p.name}")
        lines.append(f"`{p.base_url}` · 金鑰 `{p.key_ref}`（{keys} 把{pasted}）")
        for m in catalog.models(p.id):
            mark = "🟢" if m.enabled else "⚫"
            price = (
                f"${m.price_in:g} / ${m.price_out:g}" if m.price_in or m.price_out else "未填價格"
            )
            line = f"- {mark} {m.display_name} `{m.model_id}` · {m.kind} · {price}"
            if summary := capability_summary(m.capabilities):
                line += f" · {summary}"
            lines.append(line)
    lines.append("### 角色")
    for role, label in ROLES.items():
        empty = "跟著聊天模型" if role == "fast" else "（沒有可用的模型）"
        chain = " → ".join(catalog.label(m) for m in catalog.role(role)) or empty
        lines.append(f"- {label}：{chain}")
    seeing = next((m for m in catalog.role("default") if m.capabilities.get("vision")), None)
    lines.append(f"- 👁 看圖：{catalog.label(seeing) if seeing else '聊天模型都不能看圖'}（自動）")
    lines.append("-# 價格是每百萬 token 的 USD（輸入 / 輸出）。修改、停用或刪除按 ✏️ 管理模型。")
    return _clip("\n".join(lines), PAGE_CHARS)


@dataclass(frozen=True, slots=True)
class Status:
    """總覽的內容：開面板、每次變更、按 🔄 時重新讀。"""

    modes: dict[str, bool]
    """`AccessControl.modes()`：緊急停止、維護模式、內測模式。"""
    spend: dict[Period, tuple[float, float]]
    """`TrialQuota.global_spend()`：今天、本月的 `(花費, 預算)`，USD。"""
    fail_open: FailOpen | None = None
    """審查 fail-open 開著時的到期時間與原因；沒開（或已到期）是 None。"""
    pending: int = 0
    """🛡️ 審查佇列待處理的事件數（#207）。"""
    report: StatusReport | None = None
    """模型、費用與主機的統計（#139）。"""
    pending_skills: int = 0
    """🛡️ 所有伺服器等待審核的技能數（#651）。"""


@dataclass(frozen=True, slots=True)
class Home:
    """面板讀寫的對象。"""

    access: AccessControl
    quota: TrialQuota
    board: StatusBoard
    """🏠 模型、費用與主機的統計。"""
    moderation: ModerationRepo
    """🛡️ 審查頁的事件佇列。"""
    flags: LayeredFlags
    """🧰 功能旗標的實際狀態與寫入。"""
    flag_repo: FlagRepo
    """🧰 讀某一層自己的設定（`LayeredFlags` 只回答「開不開」，不分是開還是沿用）。"""
    quota_repo: QuotaRepo
    """💳 配額與預算：列出所有覆寫、寫入前讀目前的值。"""
    quota_defaults: Mapping[str, float]
    """💳 每個配額 key 的預設（`config/default.yaml`），顯示用。"""
    fail_open: ModerationFailOpen
    """🛡️ 審查 fail-open 的狀態與寫入；總覽也顯示狀態。"""
    debug: DebugMode
    """⚙️ 除錯模式的開關與查看。"""
    billing: Billing
    """💳 計費模式、等級與授予（#318）；模型的最低等級也從這裡讀等級。"""
    review_chain: Callable[[], Sequence[ModerationProvider]]
    """🧪 測試文字審查用：目前的主要模型與備援（#575）。"""
    image_review_chain: Callable[[], Sequence[ImageModerationProvider]]
    """🧪 測試圖片審查用（#662）。"""
    violations: ViolationRecorder
    """🛡️ 標成誤判：放行相同內容、解除自動冷卻（#598）。"""
    search: SearchDefault
    sites: SearchSites
    """🧰 預設的搜尋來源（#639）。"""
    skills: UserSkills
    """🛡️ 審核分享到伺服器的技能（#651）。"""

    async def status(self) -> Status:
        return Status(
            await self.access.modes(),
            await self.quota.global_spend(),
            await self.fail_open.status(),
            await self.moderation.pending_count(),
            await self.board.report(),
            await self.skills.pending_count(),
        )


def home_text(status: Status) -> str:
    modes = status.modes
    lines = ["## 🏠 總覽", "### 狀態"]
    lines.append(
        "- 🛑 緊急停止：**開啟中**，所有人都只會收到「維護中」"
        if modes[KILL_SWITCH]
        else "- 🛑 緊急停止：關閉"
    )
    lines.append(
        "- 🛠️ 維護模式：**開啟中**，只有 Developer 能用"
        if modes[MAINTENANCE]
        else "- 🛠️ 維護模式：關閉"
    )
    lines.append(
        "- 🔒 內測模式：**開啟中**，只開放給內測名單" if modes[BETA_MODE] else "- 🔒 內測模式：關閉"
    )
    if status.fail_open is not None:
        lines.append(f"- **{fail_open_line(status.fail_open)}**")
    lines.append(
        f"- 🛡️ 審查佇列：**{status.pending} 筆待處理**，到 🛡️ 審查頁處理"
        if status.pending
        else "- 🛡️ 審查佇列：沒有待處理的事件"
    )
    if status.pending_skills:
        lines.append(f"- 🧩 技能審核：**{status.pending_skills} 個等待中**，到 🛡️ 審查頁處理")
    lines.append("### 費用（全域，台灣時間）")
    for period, (spent, budget) in status.spend.items():
        # 預算 0 就是停止服務（02 §3.4）
        share = f"（{spent / budget:.0%}）" if budget > 0 else "（預算是 0，已停止服務）"
        lines.append(f"- {_PERIOD[period]}：${spent:.4f} / ${budget:g}{share}")
    return "\n".join(lines)


def _flag_label(row: FlagRow) -> str:
    f = row.feature
    match row.status:
        case "on":
            state = "🟢 開"
        case "off":
            state = f"⛔ 關（{FLAG_CLOSER[row.layer]}）" if row.layer else "⛔ 關"
        case _:
            state = "🟡 部分關閉"
    return f"{f.emoji} {f.label} · {state}"


def _own_label(row: FlagRow, layer: FlagLayer) -> str:
    """這一層自己對這項功能的設定。"""
    if row.mixed:
        return "各工具設定不同"
    own = row.own[0]
    if own is None:
        return "沿用預設" if layer == "global" else "沿用上層"
    if own:
        return "開（覆蓋預設）" if layer == "global" else "開（等於沿用上層）"
    return "關"


SEARCH_SOURCES: dict[Source, tuple[str, str]] = {
    "searxng": ("SearXNG", "自架，免費"),
    "exa": ("Exa", "每次搜尋都要付費"),
}
SEARCH_TEXT = (
    "### 🔎 預設搜尋\n"
    "-# 先用選的這個；它失敗、結果太少或網頁打不開時，再用另一個補。所有伺服器都一樣，即時生效。"
)
SEARCH_SINGLE = (
    "### 🔎 預設搜尋\n-# `SEARXNG_URL` 和 `EXA_API_KEY` 都設定時才能選；現在只用有設定的那一個。"
)


SITE_TIERS: dict[Tier, tuple[str, str]] = {
    "first": ("優先", "搜尋結果裡有就先讀"),
    "later": ("往後排", "排在沒設定的網站後面"),
    "last": ("最後才用", "其他來源不到 3 頁時才讀"),
    "blocked": ("不使用", "不讀也不列出；使用者明確要看時才用"),
}


def sites_text(order: SiteOrder) -> str:
    """只列數量：名單可能很長。"""
    counts = " ・ ".join(
        f"{label} {len(getattr(order, tier))}" for tier, (label, _) in SITE_TIERS.items()
    )
    return (
        f"### 📰 來源順序\n{counts}\n-# 搜尋先讀哪些網站、哪些不使用。所有伺服器都一樣，即時生效。"
    )


def flags_text(
    rows: Sequence[FlagRow],
    layer: FlagLayer,
    scope_id: int | None,
    note: str = "",
) -> str:
    place = {
        "global": "",
        "guild": f"（`{scope_id}`）" if scope_id else "",
        "channel": f"（<#{scope_id}> `{scope_id}`）" if scope_id else "（還沒選頻道）",
    }[layer]
    lines = ["## 🧰 功能與工具", "### 🚩 功能旗標", f"正在設定：**{FLAG_LAYERS[layer]}**{place}"]
    if note:
        lines.append(note)
    lines += [f"- {_flag_label(row)} · 這層：{_own_label(row, layer)}" for row in rows]
    lines.append(
        "-# 狀態是這個地方的實際結果。下層只能關閉上層開著的功能，不能打開上層關掉的；"
        "全域「開」可以蓋掉 `config/default.yaml` 預設的關。即時生效，每個變更都寫進稽核日誌。"
    )
    return "\n".join(lines)


def _size(n: int) -> str:
    return f"{n / 2**30:.1f} GiB" if n >= 2**30 else f"{n / 2**20:.0f} MiB"


def _space(space: Space | None) -> str:
    if space is None:
        return "讀不到"
    share = space.used_bytes / space.total_bytes
    return f"{_size(space.used_bytes)} / {_size(space.total_bytes)}（{share:.0%}）"


def status_text(report: StatusReport) -> str:
    lines = ["### 模型（最近 1 小時）"]
    models = sorted(report.models.values(), key=lambda h: (-h.calls, h.name))
    for h in models:
        latency = f"{round(h.avg_latency_s * 1000)} ms" if h.avg_latency_s is not None else "—"
        lines.append(
            f"- **{h.name}**：{h.calls} 次 · 錯誤 {h.errors}（{h.error_rate:.0%}）"
            f" · 平均延遲 {latency}"
        )
    if not models:
        lines.append("- 最近 1 小時沒有呼叫模型。")
    lines.append("### 今日各模型的費用")
    lines.append(f"合計 **${report.cost_today_usd:.4f}**")
    for model_id, cost in sorted(report.cost_today_by_model.items(), key=lambda kv: -kv[1]):
        lines.append(f"- `{model_id}`：${cost:.4f}")
    if not report.cost_today_by_model:
        lines.append("- 今天還沒有費用紀錄。")
    if report.campaigns:
        lines.append("### 試用活動")
        lines += [
            f"- **{c.name}**（到 {when(c.ends_at)}）：{c.claimed} 人參加"
            f" · 到期後還在用 {c.stayed} 人 · 費用 ${c.cost_usd:.4f}"
            for c in report.campaigns
        ]
    lines.append("### 主機")
    lines.append(f"- 記憶體：{_space(report.memory)}")
    lines.append(f"- 磁碟：{_space(report.disk)}")
    lines.append(
        "-# 延遲是成功呼叫到第一個字的平均；模型統計只存在記憶體，重啟後歸零。"
        "費用依模型 ID 加總，不含工具。"
    )
    return _clip("\n".join(lines), STATUS_CHARS)


@dataclass(frozen=True, slots=True)
class AccessLists:
    """👤 使用者與伺服器頁的清單與系統頁的 Developer：開頁、每次變更、按 🔄 時重新讀。"""

    developers: list[int]
    blocks: list[Block]
    """目前有效的黑名單（永久與冷卻）。"""
    beta: list[Beta] = field(default_factory=list)
    """內測名單（使用者與伺服器）。"""
    beta_mode: bool = False


def _ref(kind: str, target_id: int) -> str:
    mention = {"user": f"<@{target_id}> ", "channel": f"<#{target_id}> "}.get(kind, "")
    return f"{mention}`{target_id}`"


def _bullets(items: Sequence[str], empty: str) -> list[str]:
    """最多列 `LIST_LIMIT` 筆；其餘註明還有幾筆，頁面才不會超過 Components V2 的上限。"""
    if not items:
        return [f"- {empty}"]
    lines = [f"- {item}" for item in items[:LIST_LIMIT]]
    if len(items) > LIST_LIMIT:
        lines.append(f"-# 還有 {len(items) - LIST_LIMIT} 筆沒有列出")
    return lines


def _block_line(block: Block) -> str:
    parts = [f"{BLOCK_KINDS[block.kind]} {_ref(block.kind, block.target_id)}"]  # type: ignore[index]
    if block.until is not None:
        parts.append(f"到 {block.until.astimezone(TAIPEI):%Y-%m-%d %H:%M}")
    if block.reason:
        parts.append(_clip(" ".join(block.reason.split()), NOTE_CHARS))
    return " · ".join(parts)


def _beta_line(entry: Beta) -> str:
    ref = _ref(entry.kind, entry.target_id)
    return f"{ref} · {_clip(' '.join(entry.note.split()), NOTE_CHARS)}" if entry.note else ref


def developers_text(developers: Sequence[int]) -> str:
    return "\n".join(
        [
            "## ⚙️ 系統",
            f"### 👥 Developer（{len(developers)}）",
            *_bullets([_ref("user", i) for i in developers], "沒有在這裡指派的"),
            "-# 主機設定 `OWNER_IDS` 裡的人也是 Developer，不列在這裡，也不能在這裡取消。",
        ]
    )


def access_text(lists: AccessLists) -> str:
    permanent = [b for b in lists.blocks if b.until is None]
    cooldown = [b for b in lists.blocks if b.until is not None]
    beta = {kind: [e for e in lists.beta if e.kind == kind] for kind in BETA_KINDS}
    lines = [
        "## 👤 使用者與伺服器",
        f"### 🔒 內測模式：{'**開啟中**' if lists.beta_mode else '關閉'}",
        "-# 開啟時只有內測名單中的使用者、或名單中伺服器裡的人能用；Developer 不受限。",
    ]
    if lists.beta_mode and not lists.beta:
        lines.append("⚠️ 名單是空的，現在沒有一般使用者能用。")
    for kind, label in BETA_KINDS.items():
        lines.append(f"### 🧪 內測{label}（{len(beta[kind])}）")
        lines += _bullets([_beta_line(e) for e in beta[kind]], "沒有")
    lines.append(f"### ⛔ 永久封鎖（{len(permanent)}）")
    lines += _bullets([_block_line(b) for b in permanent], "沒有")
    lines.append(f"### ⏳ 冷卻中（{len(cooldown)}）")
    lines += _bullets([_block_line(b) for b in cooldown], "沒有")
    lines.append("-# 時間是台灣時間；每個變更都寫進稽核日誌。黑名單優先於內測名單。")
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class Target:
    """👤 使用者與伺服器頁選好的對象。"""

    kind: BlockKind
    id: int

    @property
    def label(self) -> str:
        return f"{BLOCK_KINDS[self.kind]} {_ref(self.kind, self.id)}"


def _block_of(lists: AccessLists, target: Target) -> Block | None:
    found = (b for b in lists.blocks if (b.kind, b.target_id) == (target.kind, target.id))
    return next(found, None)


def _beta_of(lists: AccessLists, target: Target) -> Beta | None:
    found = (e for e in lists.beta if (e.kind, e.target_id) == (target.kind, target.id))
    return next(found, None)


def target_text(
    target: Target,
    lists: AccessLists,
    quota: QuotaView,
    defaults: Mapping[str, float],
    note: str = "",
) -> str:
    """選好的對象目前的狀態：封鎖、內測、配額。"""
    lines = ["## 👤 使用者與伺服器", f"### {target.label}", *([note] if note else [])]
    block = _block_of(lists, target)
    if block is None:
        lines.append("- 封鎖：沒有")
    else:
        until = block.until and f"到 {block.until.astimezone(TAIPEI):%Y-%m-%d %H:%M}"
        lines.append(f"- 封鎖：{f'⏳ 冷卻{until}' if until else '⛔ 永久'}")
        if block.reason:
            lines.append(f"  - 原因：{_clip(' '.join(block.reason.split()), REASON_CHARS)}")
    if target.kind != "channel":
        entry = _beta_of(lists, target)
        lines.append(f"- 內測名單：{'沒有' if entry is None else '✅ 在名單上'}")
        if entry is not None and entry.note:
            lines.append(f"  - 備註：{_clip(' '.join(entry.note.split()), REASON_CHARS)}")
    lines.append("**配額**")
    lines += target_quota_lines(target.kind, target.id, quota, defaults)
    lines.append("-# 時間是台灣時間；每個變更都寫進稽核日誌。黑名單優先於內測名單。")
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class ModerationQueue:
    """🛡️ 審查頁：開頁、選事件、處理之後、按 🔄 時重新讀。"""

    events: list[QueuedEvent]
    """待處理的事件，新的在前，最多 `LIST_LIMIT` 筆。"""
    total: int
    """待處理的總數。"""
    selected: QueuedEvent | None = None
    strikes: tuple[int, int] = (0, 0)
    """選到的事件的使用者，24 小時 / 7 天內算違規次數的事件數。"""
    block: Block | None = None
    """選到的事件的使用者，目前的冷卻或永久封鎖。"""
    note: str = ""
    """剛做完的處置（或沒做成的原因），顯示在標題下面；下一次重新讀就清掉。"""
    same: int = 0
    """和選到的事件內容相同的其他事件數（比 `content_hash`，不解密，#207）。"""
    kind: str = "pending"
    """篩選（`QUEUE_FILTERS` 的鍵）。"""
    user_id: int | None = None
    """只看這個人的事件；None 是所有人。"""
    page: int = 0
    """第幾頁（從 0 開始），一頁 `LIST_LIMIT` 筆。"""

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // LIST_LIMIT))


def categories(event: QueuedEvent) -> str:
    return "、".join(CATEGORY_LABELS.get(c, c) for c in event.categories)


def stamp(event: QueuedEvent) -> str:
    return f"{event.created_at.astimezone(TAIPEI):%Y-%m-%d %H:%M}"


def place(event: QueuedEvent) -> str:
    return f"<#{event.channel_id}>" if event.guild_id is not None else "私訊"


def _event_line(event: QueuedEvent) -> str:
    return (
        f"`#{event.id}` · {stamp(event)[5:]} · <@{event.user_id}> · "
        f"{TARGET_LABELS[event.target]} · {categories(event)}"
    )


def _detail_lines(queue: ModerationQueue, event: QueuedEvent) -> list[str]:
    day, week = queue.strikes
    block = queue.block
    if block is None:
        now = "沒有"
    elif block.until is None:
        now = "⛔ 永久封鎖中"
    else:
        now = f"⏳ 冷卻到 {block.until.astimezone(TAIPEI):%Y-%m-%d %H:%M}"
    lines = [
        f"### #{event.id} 詳情",
        f"- 使用者：<@{event.user_id}> `{event.user_id}` · 地方：{place(event)}",
        f"- 時間：{stamp(event)}（台灣時間）",
        f"- 對象：{TARGET_LABELS[event.target]} · 判定：{VERDICT_LABELS[event.verdict]} · "
        f"分類：{categories(event)}",
        f"- 狀態：{STATUS_LABELS[event.status]}",
        f"- 審查模型：`{_clip(event.provider, 40)}`",
        f"- 這個人算次數的違規：24 小時內 {day} 次、7 天內 {week} 次",
        f"- 同內容事件：另外 {queue.same} 筆"
        + ("（同一段文字被送了很多次，可能是洗版或測試）" if queue.same >= 3 else ""),
        f"- 目前處置：{now}",
    ]
    if event.status != "pending":
        return lines
    return [
        *lines,
        "-# ✅ 誤判：不再計入違規次數，私訊告訴他（附原文），並解除不再需要的自動冷卻。"
        "⚠️ 確認：算一次違規（回答與生圖提示詞要確認才算），不會自動冷卻。",
        "-# 📨 警告：私訊固定文字。⏳ 冷卻、⛔ 封鎖：寫進黑名單，事件同時標為確認；"
        "解除請到 👤 使用者與伺服器頁。",
    ]


def moderation_text(queue: ModerationQueue) -> str:
    lines = ["## 🛡️ 審查"]
    if queue.note:
        lines.append(queue.note)
    label = QUEUE_FILTERS[queue.kind][0]
    who = "" if queue.user_id is None else f" · 只看 <@{queue.user_id}>"
    lines.append(f"### {label}（{queue.total}）{who}")
    lines += [f"- {_event_line(e)}" for e in queue.events] or [f"- 沒有{label}的事件"]
    if queue.pages > 1:
        lines.append(f"-# 第 {queue.page + 1} / {queue.pages} 頁")
    if queue.selected is not None:
        lines += _detail_lines(queue, queue.selected)
    lines.append(
        "-# 只有 `block` 的事件進佇列，`warn` 只記錄；按「顯示原文」才解密並寫進稽核日誌。"
        "時間是台灣時間。"
    )
    return "\n".join(lines)


def parse_minutes(text: str) -> int | None:
    """冷卻分鐘數；空白 = `None`（永久）。不合法時拋出 `ValueError`。"""
    text = text.strip()
    if not text:
        return None
    if not text.isdecimal() or not 0 < int(text) <= MAX_COOLDOWN_MINUTES:
        raise ValueError(f"冷卻分鐘數要填 1 到 {MAX_COOLDOWN_MINUTES}（365 天）的整數，永久請留空")
    return int(text)


def notice(text: str) -> ui.LayoutView:
    """只有文字的 view：Components V2 的訊息不能改回純文字。"""
    view = ui.LayoutView()
    view.add_item(ui.TextDisplay(text))
    return view


def masked(keys: Sequence[str]) -> str:
    """金鑰只顯示末四碼（05 §2）。"""
    return "、".join(f"`…{k[-4:]}`" for k in keys)


def split_keys(text: str) -> list[str]:
    """逗號或換行分隔的金鑰。"""
    return [k.strip() for k in text.replace("\n", ",").split(",") if k.strip()]


def vendor_options(catalog: Catalog) -> list[discord.SelectOption]:
    """還沒加入的內建廠商（標出主機上有沒有金鑰），最後是「其他 OpenAI 相容」（#104）。"""
    existing = {p.name for p in catalog.providers()}
    options = []
    for v in VENDORS:
        if v.adapter is None or v.name in existing:
            continue
        keys = catalog.env_keys(v.key_env)
        note = f"主機上有 {keys} 把金鑰" if keys else f"主機的 .env 還沒有 {v.key_env}"
        options.append(discord.SelectOption(label=v.label, value=v.name, description=note))
    options.append(
        discord.SelectOption(
            label="其他 OpenAI 相容…",
            value=CUSTOM,
            description="自己填名稱、base URL 和放金鑰的環境變數名稱",
        )
    )
    return options[:MAX_OPTIONS]


def fits(role: str, model: ModelRecord) -> bool:
    """這個模型能不能當這個角色（不管有沒有啟用）。"""
    return model.kind in ROLE_KINDS[role] and (
        role != "moderation_image" or reviews_images(model.model_id, model.capabilities)
    )


def role_options(
    catalog: Catalog, role: str, chosen: Sequence[int], *, exclude: int | None = None
) -> list[discord.SelectOption]:
    """角色可以選的模型（`fits`、可用），依目錄順序；`chosen` 的預先選好。"""
    return [
        discord.SelectOption(
            label=catalog.label(m)[:100],
            value=str(m.id),
            description=m.model_id[:100],
            default=m.id in chosen,
        )
        for m in catalog.models()
        if fits(role, m) and catalog.usable(m) and m.id != exclude
    ]


def page_count(count: int) -> int:
    """選單一頁 `MAX_OPTIONS` 個，總共幾頁；沒有選項也算一頁。"""
    return max(1, -(-count // MAX_OPTIONS))


def on_page[T](options: Sequence[T], page: int) -> list[T]:
    """選單第 `page` 頁（從 0 開始）的選項；超過最後一頁時給最後一頁。"""
    start = min(page, page_count(len(options)) - 1) * MAX_OPTIONS
    return list(options[start : start + MAX_OPTIONS])


async def probe(catalog: Catalog, provider: ProviderRecord) -> str:
    """🧪 用供應商的第一個模型打一次最小請求（1 個 token），回傳結果訊息。

    第一個模型是生圖模型時，生一張測試圖（會花一張圖的費用），附上網址。
    """
    models = catalog.models(provider.id)
    model = next((m for m in models if m.enabled), models[0] if models else None)
    if model is None:
        return f"**{provider.name}** 還沒有模型，請先用 ➕ 新增模型。"
    if model.kind == "image":
        return await _probe_image(catalog, provider, model)
    request = ChatRequest(
        model=model.model_id,
        messages=(Message("user", "ping"),),
        params=GenParams(max_tokens=1),
    )
    started = time.monotonic()
    try:
        async for _ in catalog.chat_provider(model).stream(request):
            pass
    except (ProviderError, UnknownAdapter) as exc:
        return f"❌ **{provider.name}**（`{model.model_id}`）：{exc}"
    ms = round((time.monotonic() - started) * 1000)
    return f"✅ **{provider.name}**（`{model.model_id}`）回應正常，{ms} ms。"


async def _probe_image(catalog: Catalog, provider: ProviderRecord, model: ModelRecord) -> str:
    started = time.monotonic()
    try:
        url = await catalog.image_provider(model).generate(PROBE_PROMPT)
    except (ProviderError, UnknownAdapter) as exc:
        return f"❌ **{provider.name}**（`{model.model_id}`）：{exc}"
    ms = round((time.monotonic() - started) * 1000)
    return f"✅ **{provider.name}**（`{model.model_id}`）生圖正常，{ms} ms：[測試圖]({url})"


async def probe_review(chain: Sequence[ModerationProvider]) -> str:
    """🧪 主要模型與每個備援都真的審查一次，回傳哪些能用、為什麼失敗（#575）。

    平常主要模型正常時不會用到備援，壞了也看不出來。
    """
    if not chain:
        return "⛔ 沒有可用的文字審查模型，或都沒有金鑰。"

    async def one(provider: ModerationProvider) -> tuple[bool, str]:
        started = time.monotonic()
        try:
            scores = await provider.classify(REVIEW_SAMPLE)
        except ModerationUnavailable as exc:
            return False, f"❌ `{provider.name}`：{exc}"
        ms = round((time.monotonic() - started) * 1000)
        if scores:
            names = "、".join(s.category.value for s in scores)
            return True, f"⚠️ `{provider.name}`：有回應，但把問候判成 {names}，{ms} ms"
        return True, f"✅ `{provider.name}`：正常，{ms} ms"

    results = await asyncio.gather(*(one(p) for p in chain))
    lines = [
        "**文字審查測試**（依嘗試的順序）",
        *(f"{i}. {t}" for i, (_, t) in enumerate(results, 1)),
    ]
    if not any(ok for ok, _ in results):
        lines.append("⛔ 全部失敗：現在的訊息會被擋下。")
    return "\n".join(lines)


async def probe_image_review(chain: Sequence[ImageModerationProvider]) -> str:
    """🧪 主要模型與每個備援都審查兩張圖：問候要判安全、威脅要判不安全（#662）。

    只送問候的話，看不到圖、一律回答安全的模型也會通過。
    """
    if not chain:
        return "⛔ 沒有可用的圖片審查模型，或都沒有金鑰：現在的圖片都不會交給模型。"

    async def one(provider: ImageModerationProvider) -> str:
        started = time.monotonic()
        try:
            calm = await provider.classify_image("image/png", CALM)
            threat = await provider.classify_image("image/png", THREAT)
        except ModerationUnavailable as exc:
            return f"❌ `{provider.name}`：{exc}"
        ms = round((time.monotonic() - started) * 1000)
        if not threat:
            return f"❌ `{provider.name}`：沒看出圖片裡的威脅，可能看不到圖，請換一個模型"
        if calm:
            names = "、".join(s.category.value for s in calm)
            return f"⚠️ `{provider.name}`：有回應，但把問候的圖判成 {names}"
        return f"✅ `{provider.name}`：正常，兩張共 {ms} ms"

    results = await asyncio.gather(*(one(p) for p in chain))
    lines = ["**圖片審查測試**（依嘗試的順序）"]
    return "\n".join([*lines, *(f"{i}. {t}" for i, t in enumerate(results, 1))])


PRICE_LABEL = "每百萬 token 價格 USD（輸入 / 輸出 / 快取）"
PRICE_HINT = "0.3 / 1.2 / 0.006（可留空，留空不計入預算）"


def prices_text(model: ModelRecord) -> str:
    """`parse_prices` 看得懂的寫法；都是 0（沒填）時是空字串。"""
    prices = (model.price_in, model.price_out, model.price_cache_hit)
    return " / ".join(f"{p:.12g}" for p in prices) if any(prices) else ""


def parse_prices(text: str) -> tuple[float, float, float]:
    """「輸入 / 輸出 / 快取命中」，每百萬 token；快取命中可省略（等於 0）。

    留空表示不填價格，存成 0：成本算 0、不計入預算（#298）。
    """
    if not text.strip():
        return 0.0, 0.0, 0.0
    parts = [p.strip() for p in text.replace("，", "/").replace(",", "/").split("/") if p.strip()]
    if not 2 <= len(parts) <= 3:
        raise ValueError("價格要填「輸入 / 輸出」或「輸入 / 輸出 / 快取命中」")
    values = [float(p.lstrip("$")) for p in parts]
    if not all(math.isfinite(v) for v in values):
        # float() 也接受 nan 和 inf
        raise ValueError("價格要填數字")
    if any(v < 0 for v in values):
        raise ValueError("價格不能是負的")
    return values[0], values[1], values[2] if len(values) == 3 else 0.0


def pick_options(
    found: list[Discovered], existing: set[str], keyword: str = ""
) -> list[discord.SelectOption]:
    """還沒加入的模型（可以用關鍵字篩選），最多 25 個。"""
    keyword = keyword.strip().lower()
    return [
        discord.SelectOption(label=d.model_id[:100], value=d.model_id[:100])
        for d in found
        if d.model_id not in existing and keyword in d.model_id.lower()
    ][:MAX_OPTIONS]


def staff(role: Role) -> bool:
    """Developer 才看得到（02 §3.0）。"""
    return role == "developer"


class _StaffOnly:
    """Developer 才能操作；每次都重新查角色，被取消 Developer 後立刻失效。"""

    def _access(self) -> AccessControl:
        return self._panel.home.access  # type: ignore[attr-defined, no-any-return]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if staff(await role_of(interaction, self._access())):
            return True
        await interaction.response.send_message(DENIED, ephemeral=True)
        return False


class AdminPanel(_StaffOnly, PanelView):
    """`/admin` 面板（D20）。頁面與順序在 `ADMIN`（#464）。"""

    def __init__(
        self, catalog: Catalog, discover: Discover, role: Role, home: Home, status: Status
    ) -> None:
        super().__init__(ADMIN, role)
        self.catalog = catalog
        self.discover = discover
        self.home = home
        self.status = status
        self.lists: AccessLists | None = None
        """👤 使用者與伺服器頁、⚙️ 系統頁的資料：切換到那一頁、每次變更、按 🔄 時讀。"""
        self.target: Target | None = None
        """👤 選好的對象；None 是顯示清單。"""
        self.queue: ModerationQueue | None = None
        """🛡️ 審查頁的資料：切換到審查頁、選事件、處理之後、按 🔄 時讀。"""
        self.flag_layer: FlagLayer = "global"
        self.flag_guild: int | None = None
        """開面板的伺服器；切換到功能與工具頁時從 interaction 讀。"""
        self.flag_channel: int | None = None
        self.flag_feature = ADMIN_FEATURES[0]
        self.flag_rows: list[FlagRow] = []
        """🧰 功能與工具頁的資料：切換到該頁、換層、選頻道、變更之後、按 🔄 時讀。"""
        self.flag_note = ""
        self.search_source: Source = "searxng"
        self.site_order = SiteOrder()
        self.quota = QuotaView()
        """💳 配額與預算的資料：切換到方案與額度頁、變更之後、按 🔄 時讀。"""
        self.quota_note = ""
        self.fail_open_note = ""
        """🛡️ 審查頁 fail-open 區塊的結果訊息。"""
        self.system_note = ""
        """⚙️ 系統頁除錯模式區塊的結果訊息。"""
        self.debug_sessions: list[DebugSession] = []
        self.debug_user: int | None = None
        """⚙️ 開著除錯模式的使用者（切換到系統頁、變更、按 🔄 時讀），與選單選到的那一位。"""
        self.render()

    def _access(self) -> AccessControl:
        return self.home.access

    def home_page(self) -> list[ui.Item["AdminPanel"]]:
        killed = self.status.modes[KILL_SWITCH]
        kill = ui.Button[AdminPanel](
            label="▶️ 解除緊急停止" if killed else "🛑 緊急停止",
            style=discord.ButtonStyle.success if killed else discord.ButtonStyle.danger,
            custom_id=self.custom_id("kill"),
        )
        kill.callback = self._kill  # type: ignore[method-assign]
        maintenance = ui.Button[AdminPanel](
            label="🛠️ 關閉維護模式" if self.status.modes[MAINTENANCE] else "🛠️ 開啟維護模式",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("maintenance"),
        )
        maintenance.callback = self._maintenance  # type: ignore[method-assign]
        reload = ui.Button[AdminPanel](
            label="🔄 重新整理",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("reload"),
        )
        reload.callback = self._reload  # type: ignore[method-assign]
        items: list[ui.Item[AdminPanel]] = [
            ui.TextDisplay(home_text(self.status)),
            ui.ActionRow(kill, maintenance, reload),
        ]
        if self.status.report is not None:
            items.append(ui.TextDisplay(status_text(self.status.report)))
        return items

    async def _kill(self, interaction: discord.Interaction) -> None:
        """緊急停止：開啟要二次確認，解除不用。

        按鈕上寫的是按下去的效果，所以依面板畫出來時的狀態決定開或關。
        """
        if not self.status.modes[KILL_SWITCH]:
            await interaction.response.send_message(view=KillConfirm(self), ephemeral=True)
            return
        await self.home.access.set_runtime(
            KILL_SWITCH, False, actor_id=interaction.user.id, reason=None
        )
        await self._reload(interaction)

    async def _maintenance(self, interaction: discord.Interaction) -> None:
        on = not self.status.modes[MAINTENANCE]
        actor = interaction.user.id
        await self.home.access.set_runtime(MAINTENANCE, on, actor_id=actor, reason=None)
        await self._reload(interaction)

    async def _reload(self, interaction: discord.Interaction) -> None:
        self.status = await self.home.status()
        await interaction.response.edit_message(view=self.render())

    async def reload(self) -> None:
        """重新讀總覽的狀態，用開面板的 interaction 重畫（從另外開的確認訊息改完之後）。"""
        self.status = await self.home.status()
        await self.refresh()

    async def _switch(self, interaction: discord.Interaction) -> None:
        # 頁面是同步畫的：切過去之前先讀最新的資料
        selected = _selected(interaction)
        if selected == "home":
            self.status = await self.home.status()
        elif selected == "access":
            self.target, self.quota_note = None, ""
            await self.reload_lists()
        elif selected == "moderation":
            self.fail_open_note = ""
            self.status = await self.home.status()
            self.queue = await self.load_queue()
        elif selected == "controls":
            self.flag_guild, self.flag_note = interaction.guild_id, ""
            await self.reload_flags()
        elif selected == "plans":
            self.quota_note = ""
            await self.reload_quotas()
        elif selected == "system":
            self.system_note = ""
            await self.reload_lists()
            await self.reload_debug()
        await super()._switch(interaction)

    def fail_open_items(self) -> list[ui.Item["AdminPanel"]]:
        if self.status.fail_open is None:
            toggle = ui.Button[AdminPanel](
                label="⚠️ 暫時 fail-open…",
                style=discord.ButtonStyle.danger,
                custom_id=self.custom_id("fail_open"),
            )
            toggle.callback = self._fail_open  # type: ignore[method-assign]
        else:
            toggle = ui.Button[AdminPanel](
                label="✅ 恢復 fail-closed",
                style=discord.ButtonStyle.success,
                custom_id=self.custom_id("fail_closed"),
            )
            toggle.callback = self._fail_closed  # type: ignore[method-assign]
        return [
            ui.TextDisplay(fail_open_text(self.status.fail_open, self.fail_open_note)),
            ui.ActionRow(toggle),
        ]

    def system_page(self) -> list[ui.Item["AdminPanel"]]:
        assert self.lists is not None  # 切換到系統頁時一定先讀過（`_switch`）
        assign = ui.Button[AdminPanel](
            label="➕ 指派 Developer",
            style=discord.ButtonStyle.primary,
            custom_id=self.custom_id("assign"),
        )
        assign.callback = self._assign_developer  # type: ignore[method-assign]
        unassign = ui.Button[AdminPanel](
            label="➖ 取消 Developer",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("unassign"),
        )
        unassign.callback = self._unassign_developer  # type: ignore[method-assign]
        refresh = ui.Button[AdminPanel](
            label="🔄 重新整理",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("system_refresh"),
        )
        refresh.callback = self._refresh_system  # type: ignore[method-assign]
        items: list[ui.Item[AdminPanel]] = [
            ui.TextDisplay(developers_text(self.lists.developers)),
            ui.ActionRow(assign, unassign, refresh),
            ui.TextDisplay(system_text(self.debug_sessions, self.system_note)),
        ]
        if self.debug_sessions:
            pick = ui.Select[AdminPanel](
                placeholder="選一位開著除錯模式的使用者…",
                options=[
                    discord.SelectOption(
                        label=f"{d.user_id} · 到 {until_text(d.until)}",
                        value=str(d.user_id),
                        default=d.user_id == self.debug_user,
                    )
                    for d in self.debug_sessions[:DEBUG_LIST]
                ],
                custom_id=self.custom_id("debug_pick"),
            )
            pick.callback = self._debug_pick  # type: ignore[method-assign]
            items.append(ui.ActionRow(pick))
        buttons = [
            ("debug_on", "🔍 開啟除錯模式…", discord.ButtonStyle.danger, self._debug_on, False),
            ("debug_view", "👁 查看對話", discord.ButtonStyle.primary, self._debug_view, True),
            ("debug_off", "⏹ 關閉除錯模式", discord.ButtonStyle.secondary, self._debug_off, True),
            ("turn", "🧾 查詢一次回答…", discord.ButtonStyle.secondary, self._turn_usage, False),
        ]
        row = ui.ActionRow[AdminPanel]()
        for key, label, style, callback, needs_user in buttons:
            button = ui.Button[AdminPanel](
                label=label,
                style=style,
                custom_id=self.custom_id(key),
                disabled=needs_user and self.debug_user is None,
            )
            button.callback = callback  # type: ignore[method-assign]
            row.add_item(button)
        items.append(row)
        return items

    async def reload_debug(self) -> None:
        self.debug_sessions = await self.home.debug.active()
        if self.debug_user not in {d.user_id for d in self.debug_sessions}:
            self.debug_user = None

    async def _debug_on(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(DebugOnModal(self))

    async def _turn_usage(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TurnUsageModal(self))

    async def _debug_pick(self, interaction: discord.Interaction) -> None:
        picked = _selected(interaction)
        self.debug_user = int(picked) if picked.isdecimal() else None
        await interaction.response.edit_message(view=self.render())

    async def _debug_view(self, interaction: discord.Interaction) -> None:
        if self.debug_user is None:
            await interaction.response.send_message(DEBUG_PICK, ephemeral=True)
        else:
            await DebugViewer(self, self.debug_user).show(interaction, first=True)

    async def _debug_off(self, interaction: discord.Interaction) -> None:
        if self.debug_user is None:
            await interaction.response.send_message(DEBUG_PICK, ephemeral=True)
            return
        target = self.debug_user
        closed = await self.home.debug.disable(target, actor_id=interaction.user.id)
        _audit(interaction, "debug_off", debug_user=target, changed=closed)
        self.system_note = (
            f"✅ 已關閉 <@{target}> 的除錯模式。"
            if closed
            else f"<@{target}> 的除錯模式本來就沒開（可能已經到期，或被別人關了），沒有變更。"
        )
        await self.reload_debug()
        await interaction.response.edit_message(view=self.render())

    async def _fail_open(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(FailOpenModal(self))

    async def _fail_closed(self, interaction: discord.Interaction) -> None:
        """提前恢復 fail-closed：回到安全的預設，不用二次確認，但寫稽核。"""
        closed = await self.home.fail_open.disable(actor_id=interaction.user.id)
        _audit(interaction, "moderation_fail_closed", changed=closed)
        self.fail_open_note = (
            "✅ 已恢復 fail-closed。"
            if closed
            else "本來就是 fail-closed（可能已經到期，或被別人恢復了），沒有變更。"
        )
        self.status = await self.home.status()
        await interaction.response.edit_message(view=self.render())

    async def _refresh_system(self, interaction: discord.Interaction) -> None:
        self.system_note = ""
        await self.reload_lists()
        await self.reload_debug()
        await interaction.response.edit_message(view=self.render())

    async def enable_fail_open(self, actor_id: int, pending: "PendingFailOpen") -> FailOpen:
        """寫入（和稽核同一個交易）並重新讀狀態；結果顯示在審查頁。"""
        found = await self.home.fail_open.enable(
            pending.hours, actor_id=actor_id, reason=pending.reason
        )
        log.info(
            "admin_change",
            user_id=actor_id,
            action="moderation_fail_open",
            hours=pending.hours,
            until=found.until.isoformat(),
        )
        self.fail_open_note = f"⚠️ 已開啟 fail-open，到 {until_text(found.until)}（台灣時間）。"
        self.status = await self.home.status()
        return found

    async def load_lists(self) -> "AccessLists":
        access = self.home.access
        return AccessLists(
            await access.developers(),
            await access.blocks(),
            await access.beta_list(),
            (await access.modes())[BETA_MODE],
        )

    async def reload_lists(self) -> None:
        self.lists = await self.load_lists()
        if self.target is not None:
            await self.reload_quotas()

    def access_page(self) -> list[ui.Item["AdminPanel"]]:
        assert self.lists is not None  # 切換到這一頁時一定先讀過（`_switch`）
        style = discord.ButtonStyle
        if self.target is None:
            on = self.lists.beta_mode
            return [
                ui.TextDisplay(access_text(self.lists)),
                self._row(
                    ("target", "🔍 查看 / 設定一個對象…", style.primary, self._pick_target),
                    (
                        "beta_mode",
                        "🔒 關閉內測模式" if on else "🔒 開啟內測模式",
                        style.secondary,
                        self._beta_mode,
                    ),
                    ("reload_access", "🔄 重新整理", style.secondary, self._reload_access),
                ),
            ]
        tier = "💳 等級與重置…" if self.target.kind == "user" else "💳 等級…"
        actions = [("block", "⛔ 封鎖 / 冷卻…", style.danger, self._block)]
        if _block_of(self.lists, self.target) is not None:
            actions.append(("unblock", "解除封鎖…", style.secondary, self._unblock))
        if self.target.kind != "channel":
            if _beta_of(self.lists, self.target) is None:
                actions.append(("beta_add", "➕ 加入內測名單…", style.secondary, self._beta_add))
            else:
                actions.append(
                    ("beta_remove", "➖ 移出內測名單…", style.secondary, self._beta_remove)
                )
        actions.append(("target_quota", "✏️ 設定配額…", style.secondary, self._target_quota))
        if self.target.kind != "channel":
            actions.append(("target_billing", tier, style.secondary, self._target_billing))
        text = target_text(
            self.target, self.lists, self.quota, self.home.quota_defaults, self.quota_note
        )
        return [
            ui.TextDisplay(text),
            self._row(*actions),
            self._row(
                ("target", "🔍 換一個對象…", style.primary, self._pick_target),
                ("target_back", "↩️ 回清單", style.secondary, self._target_back),
                ("reload_access", "🔄 重新整理", style.secondary, self._reload_access),
            ),
        ]

    def _row(
        self,
        *buttons: tuple[
            str, str, discord.ButtonStyle, Callable[[discord.Interaction], Awaitable[None]]
        ],
    ) -> ui.ActionRow["AdminPanel"]:
        row = ui.ActionRow[AdminPanel]()
        for action, label, color, callback in buttons:
            button = ui.Button[AdminPanel](
                label=label, style=color, custom_id=self.custom_id(action)
            )
            button.callback = callback  # type: ignore[method-assign, assignment]
            row.add_item(button)
        return row

    async def _pick_target(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TargetModal(self))

    async def show_target(self, interaction: discord.Interaction, target: Target | None) -> None:
        self.target, self.quota_note = target, ""
        await self.done(interaction)

    async def _target_back(self, interaction: discord.Interaction) -> None:
        await self.show_target(interaction, None)

    async def _target_quota(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(QuotaModal(self, self.target))

    async def _target_billing(self, interaction: discord.Interaction) -> None:
        target = self._target()
        assert target.kind != "channel"  # 頻道沒有這個按鈕
        view = await TargetBilling(
            target.kind, target.id, self.home.billing, self.interaction_check
        ).load()
        await interaction.response.send_message(view=view, ephemeral=True)

    async def _assign_developer(self, interaction: discord.Interaction) -> None:
        await self._developer_modal(interaction, assign=True)

    async def _unassign_developer(self, interaction: discord.Interaction) -> None:
        await self._developer_modal(interaction, assign=False)

    async def _developer_modal(self, interaction: discord.Interaction, *, assign: bool) -> None:
        await interaction.response.send_modal(DeveloperModal(self, assign=assign))

    async def _beta_mode(self, interaction: discord.Interaction) -> None:
        """不在 02 §3.0 的危險操作清單，所以不用二次確認。

        按鈕上寫的是按下去的效果，所以依面板畫出來時的狀態決定開或關。
        """
        assert self.lists is not None
        on = not self.lists.beta_mode
        await self.home.access.set_runtime(BETA_MODE, on, actor_id=interaction.user.id, reason=None)
        self.status = await self.home.status()  # 總覽也顯示內測模式
        await self.done(interaction)

    def _target(self) -> Target:
        assert self.target is not None  # 按鈕只在選好對象時出現
        return self.target

    async def _beta_add(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(BetaAddModal(self, self._target()))

    async def _beta_remove(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(BetaRemoveModal(self, self._target()))

    async def _block(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(BlockModal(self, self._target()))

    async def _unblock(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(UnblockModal(self, self._target()))

    async def _reload_access(self, interaction: discord.Interaction) -> None:
        self.quota_note = ""
        await self.reload_lists()
        await interaction.response.edit_message(view=self.render())

    async def done(self, interaction: discord.Interaction) -> None:
        """從使用者與伺服器頁、系統頁按鈕開的 Modal 送出之後：重新讀清單，直接更新面板那則訊息。"""
        await self.reload_lists()
        await interaction.response.edit_message(view=self.render())

    async def load_queue(
        self,
        selected: int | None = None,
        *,
        kind: str | None = None,
        user_id: int | Literal["keep"] | None = "keep",
        page: int | None = None,
    ) -> ModerationQueue:
        """審查頁；篩選、指定使用者、頁數沒有給就沿用目前的（#207）。

        `selected` 是選到的事件，可以是任何狀態；只有待處理的事件能處置。
        """
        current = self.queue or ModerationQueue([], 0)
        kind = current.kind if kind is None else kind
        who = current.user_id if user_id == "keep" else user_id
        page = current.page if page is None else page
        repo = self.home.moderation
        statuses = QUEUE_FILTERS[kind][1]

        async def read(page: int) -> tuple[list[QueuedEvent], int]:
            return await repo.events(
                statuses=statuses, user_id=who, offset=page * LIST_LIMIT, limit=LIST_LIMIT
            )

        events, total = await read(page)
        if not events and page > 0:  # 處理完最後一頁的最後一筆：回到新的最後一頁
            page = max(0, -(-total // LIST_LIMIT) - 1)
            events, total = await read(page)
        listed = ModerationQueue(events, total, kind=kind, user_id=who, page=page)
        event = None if selected is None else await repo.get(selected)
        if event is None:
            return listed
        now = self.home.access.now()
        strikes = [s for s in await repo.recent(event.user_id, since=now - WEEK) if counts(s)]
        day = sum(s.created_at > now - DAY for s in strikes)
        blocks = await self.home.access.blocks()
        block = next((b for b in blocks if b.kind == "user" and b.target_id == event.user_id), None)
        same = await repo.same_content(event.id)
        return replace(listed, selected=event, strikes=(day, len(strikes)), block=block, same=same)

    async def _mod_skills(self, interaction: discord.Interaction) -> None:
        await SkillAdminView(self.home.skills, self.interaction_check).show(interaction)

    def moderation_page(self) -> list[ui.Item["AdminPanel"]]:
        assert self.queue is not None  # 切換到審查頁時一定先讀過（`_switch`）
        queue = self.queue
        items: list[ui.Item[AdminPanel]] = [ui.TextDisplay(moderation_text(queue))]
        kinds = ui.Select[AdminPanel](
            options=[
                discord.SelectOption(label=f"篩選：{label}", value=key, default=key == queue.kind)
                for key, (label, _) in QUEUE_FILTERS.items()
            ],
            custom_id=self.custom_id("mod_filter"),
        )
        kinds.callback = self._mod_filter  # type: ignore[method-assign]
        items.append(ui.ActionRow(kinds))
        if queue.events:
            pick = ui.Select[AdminPanel](
                placeholder="選一筆查看…",
                options=[
                    discord.SelectOption(
                        label=f"#{e.id} · {TARGET_LABELS[e.target]} · {categories(e)}"[:100],
                        value=str(e.id),
                        default=queue.selected is not None and e.id == queue.selected.id,
                    )
                    for e in queue.events
                ],
                custom_id=self.custom_id("mod_pick"),
            )
            pick.callback = self._mod_pick  # type: ignore[method-assign]
            items.append(ui.ActionRow(pick))
        style = discord.ButtonStyle
        nav = []
        if queue.page > 0:
            nav.append(("mod_prev", "◀ 上一頁", style.secondary, self._mod_prev))
        if queue.page + 1 < queue.pages:
            nav.append(("mod_next", "▶ 下一頁", style.secondary, self._mod_next))
        if queue.user_id is None:
            nav.append(("mod_user", "🔍 指定使用者", style.secondary, self._mod_user))
        else:
            nav.append(("mod_everyone", "👥 所有人", style.secondary, self._mod_everyone))
        nav.append(("mod_reload", "🔄 重新整理", style.secondary, self._mod_reload))
        nav.append(("mod_skills", "🧩 技能審核", style.primary, self._mod_skills))
        rows = [nav]
        selected = queue.selected
        if selected is not None and selected.status == "pending":
            rows += [
                [
                    ("mod_false_positive", "✅ 誤判", style.success, self._mod_false),
                    ("mod_confirm", "⚠️ 確認", style.danger, self._mod_confirm),
                    ("mod_view", "👁 顯示原文", style.secondary, self._mod_view),
                ],
                [
                    ("mod_warn", "📨 警告", style.primary, self._mod_warn),
                    ("mod_cooldown", "⏳ 冷卻", style.primary, self._mod_cooldown),
                    ("mod_block", "⛔ 封鎖", style.danger, self._mod_block),
                ],
            ]
        elif selected is not None and selected.verdict == "block":  # 只有擋下的才存片段
            rows.append([("mod_view", "👁 顯示原文", style.secondary, self._mod_view)])
        for buttons in rows:
            row = ui.ActionRow[AdminPanel]()
            for action, label, color, callback in buttons:
                button = ui.Button[AdminPanel](
                    label=label, style=color, custom_id=self.custom_id(action)
                )
                button.callback = callback  # type: ignore[method-assign]
                row.add_item(button)
            items.append(row)
        return items + self.fail_open_items()

    def _selected_event(self) -> QueuedEvent:
        # 按鈕只在選了事件時才畫出來
        assert self.queue is not None and self.queue.selected is not None
        return self.queue.selected

    async def _mod_pick(self, interaction: discord.Interaction) -> None:
        self.queue = await self.load_queue(int(_selected(interaction)))
        await interaction.response.edit_message(view=self.render())

    async def _mod_filter(self, interaction: discord.Interaction) -> None:
        self.queue = await self.load_queue(kind=_selected(interaction), page=0)
        await interaction.response.edit_message(view=self.render())

    async def _mod_prev(self, interaction: discord.Interaction) -> None:
        await self._mod_page(interaction, -1)

    async def _mod_next(self, interaction: discord.Interaction) -> None:
        await self._mod_page(interaction, 1)

    async def _mod_page(self, interaction: discord.Interaction, step: int) -> None:
        assert self.queue is not None
        self.queue = await self.load_queue(page=max(0, self.queue.page + step))
        await interaction.response.edit_message(view=self.render())

    async def _mod_user(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(QueueUserModal(self))

    async def show_user(self, interaction: discord.Interaction, user_id: int | None) -> None:
        """🔍 指定使用者 / 👥 所有人：換人時回到第一頁，不保留選到的事件。"""
        self.queue = await self.load_queue(user_id=user_id, page=0)
        await interaction.response.edit_message(view=self.render())

    async def _mod_everyone(self, interaction: discord.Interaction) -> None:
        await self.show_user(interaction, None)

    async def _mod_reload(self, interaction: discord.Interaction) -> None:
        selected = self.queue.selected.id if self.queue and self.queue.selected else None
        self.fail_open_note = ""
        self.status = await self.home.status()
        self.queue = await self.load_queue(selected)
        await interaction.response.edit_message(view=self.render())

    async def _mod_false(self, interaction: discord.Interaction) -> None:
        """誤判：不再算違規次數、解除不再需要的自動冷卻，再私訊本人（#598）。"""
        event = self._selected_event()
        if event.status != "pending":
            await interaction.response.send_message(ALREADY_HANDLED, ephemeral=True)
            return
        if await self.home.violations.needs_view(event, interaction.user.id):
            await interaction.response.send_message(NEEDS_VIEW, ephemeral=True)
            return
        await interaction.response.defer()  # 私訊要打 Discord API，先回應 interaction
        note = await clear_event(interaction, self.home.violations, event)
        self.queue = replace(await self.load_queue(), note=note)
        await interaction.edit_original_response(view=self.render())

    async def _mod_confirm(self, interaction: discord.Interaction) -> None:
        """確認：算一次違規；狀態與稽核在同一個交易裡。"""
        event = self._selected_event()
        if event.status != "pending":
            await interaction.response.send_message(ALREADY_HANDLED, ephemeral=True)
            return
        done = await confirm_event(interaction, self.home, event)
        self.queue = await self.load_queue()
        if done:
            await interaction.response.edit_message(view=self.render())
            return
        # 另一位 Developer 先處理了：提示並重新整理
        await interaction.response.send_message(RESOLVED_ELSEWHERE, ephemeral=True)
        await self.refresh()

    async def _mod_view(self, interaction: discord.Interaction) -> None:
        """👁 顯示原文：按了才解密，和 `moderation.view` 稽核在同一個交易裡；不寫進日誌。"""
        await show_excerpt(interaction, self.home, self._selected_event().id)

    async def _refuse(self, event: QueuedEvent) -> str | None:
        """處置的對象限制（伺服器端檢查，按鈕不另外停用）：不能處置 Developer，要先取消指派
        （02 §1，和封鎖相同）。可以處置時回傳 `None`，否則是拒絕的原因。
        """
        if event.status != "pending":
            # 只有待處理的能處置：`resolve` 依 `expected` 更新，不擋的話會把已確認改成誤判
            return ALREADY_HANDLED
        if await self.home.access.role(event.user_id) == AccessRole.DEVELOPER:
            return NO_SANCTION_DEVELOPER
        return None

    async def _mod_warn(self, interaction: discord.Interaction) -> None:
        """📨 警告：bot 私訊固定文字，不含原文；私訊不到只記 `delivered=false`，不重試。"""
        event = self._selected_event()
        if denied := await self._refuse(event):
            await interaction.response.send_message(denied, ephemeral=True)
            return
        await interaction.response.defer()  # 私訊要打 Discord API，先回應 interaction
        current = await self.home.moderation.get(event.id)
        if current is None or current.status != event.status:  # 先看有沒有被處理，免得重複私訊
            note = RESOLVED_ELSEWHERE
        else:
            delivered = await send_warning(interaction, event.user_id)
            done = await self.home.moderation.warn(
                event.id,
                expected=event.status,
                delivered=delivered,
                actor_id=interaction.user.id,
                now=self.home.access.now(),
            )
            _audit(
                interaction,
                "moderation_warn",
                moderation_event=event.id,
                delivered=delivered,
                done=done,
            )
            note = (
                RESOLVED_ELSEWHERE
                if not done
                else (
                    f"📨 已私訊警告 <@{event.user_id}>；事件 #{event.id} 標為確認。"
                    if delivered
                    else f"⚠️ 私訊不到 <@{event.user_id}>（可能關閉了私訊），警告沒有送出，"
                    f"已記錄；事件 #{event.id} 標為確認。"
                )
            )
        self.queue = replace(await self.load_queue(), note=note)
        await interaction.edit_original_response(view=self.render())

    async def _mod_cooldown(self, interaction: discord.Interaction) -> None:
        event = self._selected_event()
        if denied := await self._refuse(event):
            await interaction.response.send_message(denied, ephemeral=True)
            return
        await interaction.response.send_modal(CooldownModal(self, event))

    async def _mod_block(self, interaction: discord.Interaction) -> None:
        event = self._selected_event()
        if denied := await self._refuse(event):
            await interaction.response.send_message(denied, ephemeral=True)
            return
        await interaction.response.send_modal(PermanentBlockModal(self, event))

    async def sanction(
        self, interaction: discord.Interaction, event: QueuedEvent, minutes: int | None, reason: str
    ) -> tuple[bool, str]:
        """冷卻（`minutes`）或永久封鎖（`None`）：事件標為確認、黑名單、稽核在同一個交易裡。
        回傳 `(有沒有處置, 給操作的人看的說明)`；沒處置時說明是原因（對象限制、已經被處理了）。
        """
        if denied := await self._refuse(event):
            return False, denied
        now = self.home.access.now()
        until = None if minutes is None else now + timedelta(minutes=minutes)
        done = await self.home.moderation.sanction(
            event.id,
            expected=event.status,
            until=until,
            reason=reason,
            actor_id=interaction.user.id,
            now=now,
        )
        _audit(
            interaction,
            "moderation_sanction",
            moderation_event=event.id,
            minutes=minutes,
            done=done,
        )
        self.queue = await self.load_queue()
        if not done:
            return False, RESOLVED_ELSEWHERE
        how = "永久封鎖" if until is None else f"冷卻 {minutes} 分鐘"
        icon = "⛔" if until is None else "⏳"
        note = f"{icon} 已對 <@{event.user_id}> {how}；事件 #{event.id} 標為確認。"
        self.queue = replace(self.queue, note=note)
        return True, note

    async def sanctioned(self, interaction: discord.Interaction, done: bool, text: str) -> None:
        """冷卻 Modal 送出之後：成功就更新面板，否則另外說明原因並重新整理。"""
        if done:
            await interaction.response.edit_message(view=self.render())
            return
        await interaction.response.send_message(text, ephemeral=True)
        await self.refresh()

    def flag_target(self) -> tuple[FlagLayer, int] | None:
        """正在設定的那一層與它的 ID；還沒選頻道、或不在伺服器裡時是 `None`。"""
        match self.flag_layer:
            case "global":
                return "global", 0
            case "guild":
                return None if self.flag_guild is None else ("guild", self.flag_guild)
            case _:
                if self.flag_guild is None or self.flag_channel is None:
                    return None
                return "channel", self.flag_channel

    async def reload_flags(self) -> None:
        self.search_source = await self.home.search.current()
        self.site_order = await self.home.sites.current()
        target = self.flag_target()
        if target is None:
            self.flag_rows = []
            return
        layer, scope_id = target
        self.flag_rows = await load_flag_rows(
            self.home.flags,
            self.home.flag_repo,
            layer,
            scope_id,
            guild_id=None if layer == "global" else self.flag_guild,
            channel_id=scope_id if layer == "channel" else None,
        )

    def controls_page(self) -> list[ui.Item["AdminPanel"]]:
        target = self.flag_target()
        scope_id = target[1] if target and target[0] != "global" else None
        items: list[ui.Item[AdminPanel]] = [
            ui.TextDisplay(flags_text(self.flag_rows, self.flag_layer, scope_id, self.flag_note))
        ]
        layer = ui.Select[AdminPanel](
            placeholder="要設定哪一層？",
            options=[
                discord.SelectOption(label=label, value=key, default=key == self.flag_layer)
                for key, label in FLAG_LAYERS.items()
            ],
            custom_id=self.custom_id("flag_layer"),
        )
        layer.callback = self._flag_layer  # type: ignore[method-assign]
        items.append(ui.ActionRow(layer))
        if self.flag_layer == "channel":
            channel = ui.ChannelSelect[AdminPanel](
                placeholder="選頻道…",
                channel_types=FLAG_CHANNEL_TYPES,
                default_values=[
                    discord.SelectDefaultValue(
                        id=self.flag_channel, type=discord.SelectDefaultValueType.channel
                    )
                ]
                if self.flag_channel
                else [],
                custom_id=self.custom_id("flag_channel"),
            )
            channel.callback = self._flag_channel  # type: ignore[method-assign]
            items.append(ui.ActionRow(channel))
        feature = ui.Select[AdminPanel](
            placeholder="要設定哪一項功能？",
            options=[
                discord.SelectOption(
                    label=f.label,
                    value=f.key,
                    emoji=f.emoji,
                    default=f.key == self.flag_feature.key,
                )
                for f in FLAG_FEATURES
            ],
            custom_id=self.custom_id("flag_feature"),
        )
        feature.callback = self._flag_feature  # type: ignore[method-assign]
        items.append(ui.ActionRow(feature))
        style, disabled = discord.ButtonStyle, target is None
        inherit = "↩️ 沿用預設" if self.flag_layer == "global" else "↩️ 沿用上層"
        buttons: list[tuple[str, str, discord.ButtonStyle, Callable[..., Awaitable[None]]]] = [
            ("flag_off", "⛔ 關", style.danger, functools.partial(self._flag_set, False)),
            ("flag_inherit", inherit, style.secondary, functools.partial(self._flag_set, None)),
            ("flag_reason", "📝 附原因…", style.secondary, self._flag_reason),
            ("flag_reload", "🔄 重新整理", style.secondary, self._flag_reload),
        ]
        if self.flag_layer == "global":
            buttons.insert(
                0, ("flag_on", "✅ 開", style.success, functools.partial(self._flag_set, True))
            )
        row = ui.ActionRow[AdminPanel]()
        for action, label, color, callback in buttons:
            button = ui.Button[AdminPanel](
                label=label,
                style=color,
                custom_id=self.custom_id(action),
                disabled=disabled and action != "flag_reload",
            )
            button.callback = callback  # type: ignore[method-assign, assignment]
            row.add_item(button)
        items.append(row)
        approvals = ui.Button[AdminPanel](
            label="🛡️ 要核准的工具…",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("approvals"),
        )
        approvals.callback = self._approvals  # type: ignore[method-assign]
        items.append(ui.ActionRow(approvals))
        items.append(ui.TextDisplay(SEARCH_TEXT if self.home.search.switchable else SEARCH_SINGLE))
        if self.home.search.switchable:
            search = ui.Select[AdminPanel](
                placeholder="先用哪一個搜尋？",
                options=[
                    discord.SelectOption(
                        label=label,
                        value=key,
                        description=description,
                        default=key == self.search_source,
                    )
                    for key, (label, description) in SEARCH_SOURCES.items()
                ],
                custom_id=self.custom_id("search_default"),
            )
            search.callback = self._search_default  # type: ignore[method-assign]
            items.append(ui.ActionRow(search))
        sites = ui.Button[AdminPanel](
            label="📰 來源順序…",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("search_sites"),
        )
        sites.callback = self._search_sites  # type: ignore[method-assign]
        items.append(ui.TextDisplay(sites_text(self.site_order)))
        items.append(ui.ActionRow(sites))
        return items

    def plans_page(self) -> list[ui.Item["AdminPanel"]]:
        billing = ui.Button[AdminPanel](
            label="💳 計費…",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("billing"),
        )
        billing.callback = self._billing  # type: ignore[method-assign]
        campaigns = ui.Button[AdminPanel](
            label="🎉 試用活動…",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("campaigns"),
        )
        campaigns.callback = self._campaigns  # type: ignore[method-assign]
        edit = ui.Button[AdminPanel](
            label="✏️ 設定配額…",
            style=discord.ButtonStyle.primary,
            custom_id=self.custom_id("quota_edit"),
        )
        edit.callback = self._quota_edit  # type: ignore[method-assign]
        refresh = ui.Button[AdminPanel](
            label="🔄 重新整理",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("quota_reload"),
        )
        refresh.callback = self._quota_reload  # type: ignore[method-assign]
        return [
            ui.TextDisplay("## 💳 方案與額度"),
            ui.ActionRow(billing, campaigns),
            ui.TextDisplay(quota_text(self.quota, self.home.quota_defaults, self.quota_note)),
            ui.ActionRow(edit, refresh),
        ]

    async def _approvals(self, interaction: discord.Interaction) -> None:
        view = ApprovalOverrideView(self)
        await view.load()
        await interaction.response.send_message(view=view.render(), ephemeral=True)

    async def _billing(self, interaction: discord.Interaction) -> None:
        view = await BillingView(self.home.billing, self.interaction_check).load()
        await interaction.response.send_message(view=view, ephemeral=True)

    async def _campaigns(self, interaction: discord.Interaction) -> None:
        view = await CampaignView(self.home.billing, self.interaction_check).load()
        await interaction.response.send_message(view=view, ephemeral=True)

    async def _quota_reload(self, interaction: discord.Interaction) -> None:
        self.quota_note = ""
        await self.reload_quotas()
        await interaction.response.edit_message(view=self.render())

    async def _quota_edit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(QuotaModal(self))

    async def reload_quotas(self) -> None:
        self.quota = QuotaView(
            await self.home.quota_repo.overrides(), await self.home.quota.global_spend()
        )

    async def apply_quota(self, interaction: discord.Interaction, pending: "PendingQuota") -> None:
        """設定一項配額。**預算設成 0（停止服務）**要二次確認（Leo 2026-12-12），其他直接套用。"""
        if stops_service(pending.item, pending.value):
            await interaction.response.send_message(
                view=QuotaConfirm(self, pending), ephemeral=True
            )
            return
        await self.write_quota(interaction.user.id, pending)
        await interaction.response.edit_message(view=self.render())

    async def write_quota(self, actor_id: int, pending: "PendingQuota") -> None:
        """寫入並重新讀；結果顯示在頁面上。"""
        p = pending
        target = (p.scope, p.scope_id)
        old = (await self.home.quota_repo.values([p.item.key], [target])).get((*target, p.item.key))
        await self.home.quota.set(
            p.scope, p.scope_id, p.item.key, p.value, actor_id=actor_id, reason=p.reason
        )
        log.info(
            "admin_change",
            user_id=actor_id,
            action="quota_set",
            scope=p.scope,
            scope_id=p.scope_id,
            key=p.item.key,
            value=p.value,
            changed=old != p.value,
        )
        what = (
            "改回預設（刪除覆寫）" if p.value is None else f"設成 {format_value(p.item, p.value)}"
        )
        place = choice_label(p.scope, p.item) + ("" if p.scope == "global" else f" `{p.scope_id}`")
        self.quota_note = (
            f"✅ {place}：{what}。" if old != p.value else f"{place}：本來就是這樣，沒有變更。"
        )
        await self.reload_quotas()

    async def _flag_layer(self, interaction: discord.Interaction) -> None:
        # 選單只有三個值；被偽造成別的值就留在原本那層
        layer = _selected(interaction)
        self.flag_layer = next((k for k in FLAG_LAYERS if k == layer), self.flag_layer)
        self.flag_note = ""
        await self.reload_flags()
        await interaction.response.edit_message(view=self.render())

    async def _flag_channel(self, interaction: discord.Interaction) -> None:
        self.flag_channel = int(_selected(interaction))
        self.flag_note = ""
        await self.reload_flags()
        await interaction.response.edit_message(view=self.render())

    async def _flag_feature(self, interaction: discord.Interaction) -> None:
        self.flag_feature = next(
            (f for f in FLAG_FEATURES if f.key == _selected(interaction)), self.flag_feature
        )
        await interaction.response.edit_message(view=self.render())

    async def _flag_reload(self, interaction: discord.Interaction) -> None:
        self.flag_note = ""
        await self.reload_flags()
        await interaction.response.edit_message(view=self.render())

    async def _search_sites(self, interaction: discord.Interaction) -> None:
        self.site_order = await self.home.sites.current()
        await interaction.response.send_modal(SitesModal(self))

    async def _search_default(self, interaction: discord.Interaction) -> None:
        picked = _selected(interaction)
        source = next((key for key in SEARCH_SOURCES if key == picked), self.search_source)
        changed = await self.home.search.set(source, actor_id=interaction.user.id)
        _audit(interaction, "search_default", source=source, changed=changed)
        label = SEARCH_SOURCES[source][0]
        self.flag_note = (
            f"✅ 預設搜尋改成 {label}，下一次搜尋就生效。"
            if changed
            else f"預設搜尋本來就是 {label}，沒有變更。"
        )
        await self.reload_flags()
        await interaction.response.edit_message(view=self.render())

    async def _flag_set(self, value: bool | None, interaction: discord.Interaction) -> None:
        await self.apply_flag(interaction, value, None)

    async def _flag_reason(self, interaction: discord.Interaction) -> None:
        if self.flag_target() is None:
            await interaction.response.send_message(FLAG_NO_TARGET, ephemeral=True)
            return
        await interaction.response.send_modal(FlagReasonModal(self))

    async def apply_flag(
        self, interaction: discord.Interaction, value: bool | None, reason: str | None
    ) -> None:
        """設定正在編輯的那一層。**全域關閉**要二次確認（Leo 2026-12-12 決定），其他直接套用。

        按鈕與 Modal 都走這裡；Modal 送出後也是更新面板那則訊息。
        """
        target = self.flag_target()
        if target is None:
            await interaction.response.send_message(FLAG_NO_TARGET, ephemeral=True)
            return
        pending = PendingFlag(self.flag_feature, *target, value, reason)
        if pending.layer == "global" and value is False:
            await interaction.response.send_message(view=FlagConfirm(self, pending), ephemeral=True)
            return
        await self.write_flag(interaction.user.id, pending)
        await interaction.response.edit_message(view=self.render())

    async def write_flag(self, actor_id: int, pending: "PendingFlag") -> None:
        """寫入並重新讀；結果顯示在標題下面。"""
        f = pending.feature
        changed = await set_flag(
            self.home.flags,
            self.home.flag_repo,
            f,
            pending.layer,
            pending.scope_id,
            pending.enabled,
            actor_id=actor_id,
            reason=pending.reason,
        )
        log.info(
            "admin_change",
            user_id=actor_id,
            action="flag_set",
            layer=pending.layer,
            scope_id=pending.scope_id,
            feature=f.key,
            enabled=pending.enabled,
            changed=changed,
        )
        what = {True: "開", False: "關", None: "沿用上層"}[pending.enabled]
        self.flag_note = (
            f"✅ {f.emoji} {f.label}：{FLAG_LAYERS[pending.layer]}設成「{what}」。"
            if changed
            else f"{f.emoji} {f.label}：{FLAG_LAYERS[pending.layer]}本來就是「{what}」，沒有變更。"
        )
        await self.reload_flags()

    def models_page(self) -> list[ui.Item["AdminPanel"]]:
        add = ui.Button[AdminPanel](
            label="➕ 新增供應商",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("add_provider"),
        )
        add.callback = self._add_provider  # type: ignore[method-assign]
        explore = ui.Button[AdminPanel](
            label="➕ 新增模型",
            style=discord.ButtonStyle.primary,
            custom_id=self.custom_id("explore"),
        )
        explore.callback = self._explore  # type: ignore[method-assign]
        roles = ui.Button[AdminPanel](
            label="🎭 角色", style=discord.ButtonStyle.secondary, custom_id=self.custom_id("roles")
        )
        roles.callback = self._roles  # type: ignore[method-assign]
        test = ui.Button[AdminPanel](
            label="🧪 測試", style=discord.ButtonStyle.secondary, custom_id=self.custom_id("test")
        )
        test.callback = self._test  # type: ignore[method-assign]
        keys = ui.Button[AdminPanel](
            label="🔑 金鑰", style=discord.ButtonStyle.secondary, custom_id=self.custom_id("keys")
        )
        keys.callback = self._keys  # type: ignore[method-assign]
        manage = ui.Button[AdminPanel](
            label="✏️ 管理模型",
            style=discord.ButtonStyle.primary,
            custom_id=self.custom_id("manage"),
        )
        manage.callback = self._manage  # type: ignore[method-assign]
        balance = ui.Button[AdminPanel](
            label="💰 查額度",
            style=discord.ButtonStyle.secondary,
            custom_id=self.custom_id("balance"),
        )
        balance.callback = self._balance  # type: ignore[method-assign]
        return [
            ui.TextDisplay(page_text(self.catalog)),
            ui.ActionRow(manage, explore, add),
            ui.ActionRow(roles, test, keys, balance),
        ]

    async def _add_provider(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(view=VendorPick(self), ephemeral=True)

    async def _explore(self, interaction: discord.Interaction) -> None:
        providers = [p for p in self.catalog.providers() if p.enabled]
        if not providers:
            await interaction.response.send_message("請先新增或啟用供應商。", ephemeral=True)
            return
        await interaction.response.send_message(view=ProviderPick(self, providers), ephemeral=True)

    async def _roles(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(view=RolesView(self), ephemeral=True)

    async def _test(self, interaction: discord.Interaction) -> None:
        providers = list(self.catalog.providers())
        if not providers:
            await interaction.response.send_message("還沒有供應商。", ephemeral=True)
            return
        view = ProviderPick(self, providers, purpose="test")
        await interaction.response.send_message(view=view, ephemeral=True)

    async def _balance(self, interaction: discord.Interaction) -> None:
        await self._key_picker(interaction, "balance")

    async def _keys(self, interaction: discord.Interaction) -> None:
        await self._key_picker(interaction, "keys")

    async def _key_picker(
        self, interaction: discord.Interaction, purpose: Literal["balance", "keys"]
    ) -> None:
        providers = list(self.catalog.providers())
        if not providers:
            await interaction.response.send_message("還沒有供應商。", ephemeral=True)
            return
        view = ProviderPick(self, providers, purpose=purpose)
        await interaction.response.send_message(view=view, ephemeral=True)

    async def _manage(self, interaction: discord.Interaction) -> None:
        providers = list(self.catalog.providers())
        if not providers:
            await interaction.response.send_message("還沒有供應商。", ephemeral=True)
            return
        view = ProviderPick(self, providers, purpose="manage")
        await interaction.response.send_message(view=view, ephemeral=True)

    async def stops_moderation(
        self, interaction: discord.Interaction, off: Callable[[ModelRecord], bool]
    ) -> bool:
        """停用後 `moderation` 會從能用變成沒有模型時，不停用並提示（#102）。

        審查鏈是空的會 fail-closed，bot 會拒絕所有訊息。
        """
        chain = self.catalog.role_ids("moderation")
        if not working(self.catalog, chain) or working(self.catalog, chain, off=off):
            return False
        await interaction.response.send_message(
            "⚠️ 停用後 `moderation` 角色就沒有能用的審查模型了，bot 會拒絕所有訊息，所以沒有停用。"
            "請先在 🎭 角色換成其他審查模型。",
            ephemeral=True,
        )
        return True


ADMIN = Panel[AdminPanel](
    "admin",
    (
        Page("home", "總覽", "🏠", staff, AdminPanel.home_page),
        Page("access", "使用者與伺服器", "👤", staff, AdminPanel.access_page),
        Page("plans", "方案與額度", "💳", staff, AdminPanel.plans_page),
        Page("models", "模型", "🤖", staff, AdminPanel.models_page),
        Page("controls", "功能與工具", "🧰", staff, AdminPanel.controls_page),
        Page("moderation", "審查", "🛡️", staff, AdminPanel.moderation_page),
        Page("system", "系統", "⚙️", staff, AdminPanel.system_page),
    ),
)


class KillConfirm(_StaffOnly, ui.LayoutView):
    """🛑 緊急停止的二次確認（02 §3.0）。"""

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel = panel
        confirm = ui.Button[KillConfirm](
            label="🛑 確定停止…", style=discord.ButtonStyle.danger, custom_id="admin:kill:confirm"
        )
        confirm.callback = self._confirm  # type: ignore[method-assign]
        cancel = ui.Button[KillConfirm](
            label="取消", style=discord.ButtonStyle.secondary, custom_id="admin:kill:cancel"
        )
        cancel.callback = self._cancel  # type: ignore[method-assign]
        self.add_item(
            ui.Container(
                ui.TextDisplay(KILL_WARNING), ui.ActionRow(confirm, cancel), accent_color=theme.RED
            )
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(KillReasonModal(self._panel))

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=notice("已取消，沒有緊急停止。"))


class KillReasonModal(_StaffOnly, ui.Modal, title="緊急停止"):
    """緊急停止的原因（必填），送出才真的停止；原因寫進稽核日誌。"""

    reason: ui.TextInput["KillReasonModal"] = ui.TextInput(
        label="原因（會寫進稽核日誌）",
        style=discord.TextStyle.paragraph,
        max_length=REASON_CHARS,
    )

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__()
        self._panel = panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        reason = self.reason.value.strip()
        if not reason:
            await interaction.response.send_message("請填原因，沒有緊急停止。", ephemeral=True)
            return
        await self._panel.home.access.set_runtime(
            KILL_SWITCH, True, actor_id=interaction.user.id, reason=reason
        )
        # 從確認訊息的按鈕開的 Modal：確認訊息換成完成訊息，主面板另外更新
        await interaction.response.edit_message(
            view=notice("🛑 已緊急停止。要恢復時在總覽按「▶️ 解除緊急停止」。")
        )
        await self._panel.reload()


@dataclass(frozen=True, slots=True)
class PendingFailOpen:
    """要開啟的審查 fail-open。"""

    hours: int
    reason: str


class FailOpenModal(_StaffOnly, ui.Modal, title="暫時 fail-open"):
    """原因（必填，寫進稽核日誌）與時數；送出後還要二次確認才會寫入。"""

    reason: ui.TextInput["FailOpenModal"] = ui.TextInput(
        label="原因（會寫進稽核日誌）",
        style=discord.TextStyle.paragraph,
        max_length=FAIL_OPEN_REASON_CHARS,
    )
    hours: ui.TextInput["FailOpenModal"] = ui.TextInput(
        label=f"時數（1 到 {MAX_HOURS}，到期自動恢復）", max_length=2, placeholder="1"
    )

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__()
        self._panel = panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        reason = self.reason.value.strip()
        try:
            hours = parse_hours(self.hours.value)
        except ValueError as exc:
            await interaction.response.send_message(f"⛔ {exc}，沒有開啟。", ephemeral=True)
            return
        if not reason:
            await interaction.response.send_message("⛔ 請填原因，沒有開啟。", ephemeral=True)
            return
        await interaction.response.send_message(
            view=FailOpenConfirm(self._panel, PendingFailOpen(hours, reason)), ephemeral=True
        )


class FailOpenConfirm(_StaffOnly, ui.LayoutView):
    """審查 fail-open 的二次確認（02 §3.0）：按「確定開啟」才寫入。"""

    def __init__(self, panel: AdminPanel, pending: PendingFailOpen) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel, self._pending = panel, pending
        confirm = ui.Button[FailOpenConfirm](
            label="⚠️ 確定開啟",
            style=discord.ButtonStyle.danger,
            custom_id="admin:fail_open:confirm",
        )
        confirm.callback = self._confirm  # type: ignore[method-assign]
        cancel = ui.Button[FailOpenConfirm](
            label="取消", style=discord.ButtonStyle.secondary, custom_id="admin:fail_open:cancel"
        )
        cancel.callback = self._cancel  # type: ignore[method-assign]
        text = (
            f"### ⚠️ 確定要暫時 fail-open {pending.hours} 小時嗎？\n"
            f"原因：{_clip(pending.reason, FAIL_OPEN_REASON_CHARS)}\n"
            "-# 這段時間裡，只要**所有審查模型都無法使用**，輸入、回答、生圖提示詞與圖片"
            "就不經審查直接放行；審查正常判定擋下的內容照擋。"
            "時間到會自動恢復，也可以在 🛡️ 審查頁提前恢復。"
        )
        self.add_item(
            ui.Container(
                ui.TextDisplay(text), ui.ActionRow(confirm, cancel), accent_color=theme.RED
            )
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        found = await self._panel.enable_fail_open(interaction.user.id, self._pending)
        await interaction.response.edit_message(
            view=notice(f"⚠️ 已開啟 fail-open，到 {until_text(found.until)}（台灣時間）。")
        )
        await self._panel.refresh()

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=notice("已取消，沒有開啟 fail-open。"))


class DebugOnModal(_StaffOnly, ui.Modal, title="開啟除錯模式"):
    """使用者 ID、原因（必填，寫進稽核日誌）與時數（預設 1、最長 24）；送出就開啟。"""

    user_id: ui.TextInput["DebugOnModal"] = ui.TextInput(
        label="使用者 ID", max_length=40, placeholder="123456789012345678"
    )
    reason: ui.TextInput["DebugOnModal"] = ui.TextInput(
        label="原因（會寫進稽核日誌）",
        style=discord.TextStyle.paragraph,
        max_length=FAIL_OPEN_REASON_CHARS,
    )
    hours: ui.TextInput["DebugOnModal"] = ui.TextInput(
        label=f"時數（1 到 {MAX_HOURS}，到期自動關閉）", max_length=2, default=str(DEFAULT_HOURS)
    )

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__()
        self._panel = panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        target = parse_id(self.user_id.value)
        reason = self.reason.value.strip()
        try:
            hours = parse_hours(self.hours.value)
        except ValueError as exc:
            await interaction.response.send_message(f"⛔ {exc}，沒有開啟。", ephemeral=True)
            return
        if target is None or not reason:
            await interaction.response.send_message(
                "⛔ 請填使用者 ID（數字）和原因，沒有開啟。", ephemeral=True
            )
            return
        panel = self._panel
        found = await panel.home.debug.enable(
            target, hours, actor_id=interaction.user.id, reason=reason
        )
        _audit(interaction, "debug_on", debug_user=target, hours=hours)
        panel.debug_user = target
        panel.system_note = (
            f"🔍 已開啟 <@{target}> 的除錯模式，到 {until_text(found.until)}（台灣時間）。"
        )
        await panel.reload_debug()
        await interaction.response.edit_message(view=panel.render())


class TurnUsageModal(_StaffOnly, ui.Modal, title="查詢一次回答"):
    """貼上回答卡的訊息連結，結果只有自己看得到（#681）。"""

    link: ui.TextInput["TurnUsageModal"] = ui.TextInput(
        label="訊息連結", max_length=200, placeholder="https://discord.com/channels/…"
    )

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__()
        self._panel = panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        target = turn_usage.parse_link(self.link.value)
        if target is None:
            await interaction.response.send_message(turn_usage.BAD_LINK, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.edit_original_response(
            view=notice(await self._found(interaction, *target)),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _found(self, interaction: discord.Interaction, channel_id: int, card_id: int) -> str:
        client = interaction.client
        try:
            card = await client.get_partial_messageable(channel_id).fetch_message(card_id)
        except DISCORD_ERRORS:
            return turn_usage.UNREADABLE
        ours = client.user is not None and card.author.id == client.user.id
        session_id = turn_usage.session_of(card) if ours else None
        if session_id is None:
            return turn_usage.NOT_A_CARD
        records = await self._panel.home.board.turn(
            session_id, card.created_at - turn_usage.LOOK_BACK
        )
        _audit(interaction, "turn_usage", session_id=session_id, found=len(records))
        return turn_usage.usage_text(records) if records else turn_usage.NO_USAGE


class DebugViewer(_StaffOnly, ui.LayoutView):
    """除錯模式查看某位使用者的對話（ephemeral）。**每次**顯示（含換頁、換對話）都重新確認
    還沒到期並寫 `debug.view` 稽核，稽核寫不進去就不給看；原文只放進程式碼圍欄。
    """

    def __init__(self, panel: AdminPanel, user_id: int) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel, self._user_id = panel, user_id

    async def show(
        self,
        interaction: discord.Interaction,
        *,
        conversation_id: int | None = None,
        page: int = 0,
        first: bool = False,
    ) -> None:
        view: ui.LayoutView = self
        try:
            shown = await self._panel.home.debug.view(
                self._user_id,
                conversation_id=conversation_id,
                page=page,
                actor_id=interaction.user.id,
            )
        except Exception as exc:
            log.error("debug_view_failed", error=type(exc).__name__)  # 不記錯誤內容與原文
            view = notice(DEBUG_FAILED)
        else:
            if shown is None:
                view = notice(DEBUG_ENDED)
            else:
                _audit(interaction, "debug_view", debug_user=self._user_id, page=shown.page)
                self._render(shown)
        kwargs: dict[str, Any] = {"view": view, "allowed_mentions": discord.AllowedMentions.none()}
        if first:
            await interaction.response.send_message(ephemeral=True, **kwargs)
        else:
            await interaction.response.edit_message(**kwargs)

    def _render(self, shown: "DebugPage") -> None:
        self.clear_items()
        items: list[ui.Item[DebugViewer]] = [ui.TextDisplay(debug_text(self._user_id, shown))]
        if shown.conversations:
            pick = ui.Select[DebugViewer](
                placeholder="選對話…",
                options=[
                    discord.SelectOption(
                        label=(
                            f"#{c.id} · {c.last_active_at.astimezone(TAIPEI):%m-%d %H:%M}"
                            f" · {c.messages} 則" + (" · 私訊" if c.guild_id is None else "")
                        ),
                        value=str(c.id),
                        default=c.id == shown.conversation_id,
                    )
                    for c in shown.conversations
                ],
                custom_id="admin:debug:pick",
            )
            pick.callback = self._pick  # type: ignore[method-assign]
            items.append(ui.ActionRow(pick))
        older = ui.Button[DebugViewer](
            label="◀ 較舊",
            custom_id="admin:debug:older",
            disabled=shown.page + 1 >= shown.pages,
        )
        newer = ui.Button[DebugViewer](
            label="較新 ▶", custom_id="admin:debug:newer", disabled=shown.page == 0
        )
        older.callback = functools.partial(self._turn, shown, 1)  # type: ignore[method-assign]
        newer.callback = functools.partial(self._turn, shown, -1)  # type: ignore[method-assign]
        items.append(ui.ActionRow(older, newer))
        for item in items:
            self.add_item(item)

    async def _pick(self, interaction: discord.Interaction) -> None:
        picked = _selected(interaction)
        await self.show(interaction, conversation_id=int(picked) if picked.isdecimal() else None)

    async def _turn(self, shown: "DebugPage", step: int, interaction: discord.Interaction) -> None:
        await self.show(interaction, conversation_id=shown.conversation_id, page=shown.page + step)


class DeveloperModal(_StaffOnly, ui.Modal, title="指派 Developer"):
    """指派或取消 Developer（02 §1）；原因寫進稽核日誌。"""

    user_id: ui.TextInput["DeveloperModal"] = ui.TextInput(
        label="使用者 ID", max_length=40, placeholder="123456789012345678"
    )
    reason: ui.TextInput["DeveloperModal"] = ui.TextInput(
        label="原因（會寫進稽核日誌）", style=discord.TextStyle.paragraph, max_length=REASON_CHARS
    )

    def __init__(self, panel: AdminPanel, *, assign: bool) -> None:
        super().__init__(title="指派 Developer" if assign else "取消 Developer")
        self._panel, self._assign = panel, assign

    async def on_submit(self, interaction: discord.Interaction) -> None:
        target = parse_id(self.user_id.value)
        reason = self.reason.value.strip()
        if target is None or not reason:
            await interaction.response.send_message("請填使用者 ID（數字）和原因。", ephemeral=True)
            return
        access = self._panel.home.access
        current = await access.role(target)
        if self._assign and current != AccessRole.USER:
            note = "已經是 Developer"
        elif not self._assign and access.is_builtin(target):
            note = BUILTIN_DEVELOPER
        elif not self._assign and current != AccessRole.DEVELOPER:
            note = "不是 Developer"
        else:
            role = AccessRole.DEVELOPER if self._assign else AccessRole.USER
            await access.set_role(target, role, actor_id=interaction.user.id, reason=reason)  # type: ignore[arg-type]
            await self._panel.done(interaction)
            return
        await interaction.response.send_message(f"<@{target}> {note}，沒有變更。", ephemeral=True)


@dataclass(frozen=True, slots=True)
class PendingFlag:
    """要寫入的功能旗標變更。"""

    feature: Feature
    layer: FlagLayer
    scope_id: int
    enabled: bool | None
    """None = 沿用上層。"""
    reason: str | None


class ApprovalOverrideView(_StaffOnly, ui.LayoutView):
    """🛡️ 要核准的工具（全域，02 §3.3、#279）：亮起的類別，所有地方使用前都要先核准，
    伺服器與使用者取消不了。`DANGEROUS` 工具一律要核准，不在這裡列。"""

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel = panel
        self._overrides = ApprovalOverrides(panel.home.flags, panel.home.flag_repo)
        self.required: dict[str, bool] = {}

    async def load(self) -> None:
        self.required = await self._overrides.required("global", 0)

    def render(self) -> "ApprovalOverrideView":
        self.clear_items()
        lines = ["### 🛡️ 要核准的工具（全域）"]
        lines += [
            f"- {f.emoji} {f.label}：{'**要核准**' if self.required.get(f.key) else '不用'}"
            for f in ADMIN_FEATURES
        ]
        lines.append(
            "-# 要核准的工具，執行前回答卡下面會出現「允許 / 拒絕」。"
            "伺服器可以另外加，但取消不了這裡要求的。每個變更都寫進稽核日誌。"
        )
        buttons = [self._button(f) for f in ADMIN_FEATURES]
        rows = [ui.ActionRow(*buttons[i : i + 4]) for i in range(0, len(buttons), 4)]
        self.add_item(ui.Container(ui.TextDisplay("\n".join(lines)), *rows))
        return self

    def _button(self, feature: Feature) -> ui.Button["ApprovalOverrideView"]:
        on = bool(self.required.get(feature.key))
        button = ui.Button["ApprovalOverrideView"](
            label=feature.label,
            emoji=feature.emoji,
            style=discord.ButtonStyle.danger if on else discord.ButtonStyle.secondary,
            custom_id=f"admin:approve:{feature.key}",
        )

        async def toggle(interaction: discord.Interaction) -> None:
            await self._overrides.set(feature, "global", 0, not on, actor_id=interaction.user.id)
            log.info(
                "admin_change",
                user_id=interaction.user.id,
                action="approval_set",
                feature=feature.key,
                required=not on,
            )
            await self.load()
            await interaction.response.edit_message(view=self.render())

        button.callback = toggle  # type: ignore[method-assign]
        return button


class FlagConfirm(_StaffOnly, ui.LayoutView):
    """全域關閉一項功能是危險操作：確認之後才寫入，所有伺服器與使用者都會立刻用不到。"""

    def __init__(self, panel: AdminPanel, pending: PendingFlag) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel, self._pending = panel, pending
        f = pending.feature
        confirm = ui.Button[FlagConfirm](
            label="⛔ 確定關閉", style=discord.ButtonStyle.danger, custom_id="admin:flag:confirm"
        )
        confirm.callback = self._confirm  # type: ignore[method-assign]
        cancel = ui.Button[FlagConfirm](
            label="取消", style=discord.ButtonStyle.secondary, custom_id="admin:flag:cancel"
        )
        cancel.callback = self._cancel  # type: ignore[method-assign]
        text = f"### ⛔ 確定要全域關閉「{f.emoji} {f.label}」嗎？\n"
        if pending.reason:
            text += f"原因：{_clip(pending.reason, REASON_CHARS)}\n"
        text += "-# 所有伺服器與使用者都會立刻用不到，下層也打不開；要恢復請在 /admin 再設成開。"
        self.add_item(
            ui.Container(
                ui.TextDisplay(text), ui.ActionRow(confirm, cancel), accent_color=theme.RED
            )
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        p = self._pending
        await self._panel.write_flag(interaction.user.id, p)
        await interaction.response.edit_message(
            view=notice(f"⛔ 已全域關閉 {p.feature.emoji} {p.feature.label}。")
        )
        await self._panel.refresh()

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=notice("已取消，沒有變更。"))


class FlagReasonModal(_StaffOnly, ui.Modal, title="附上原因"):
    """按 📝 時才跳：選要設成什麼，原因可以不填（寫進稽核日誌）。直接按 ⛔ / ↩️ 不用填。"""

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__()
        self._panel = panel
        labels = {"on": "開", "off": "關", "inherit": "沿用上層"}
        if panel.flag_layer == "global":
            labels["inherit"] = "沿用預設"
        else:
            del labels["on"]  # 下層設成開等於沿用上層，不用選
        self.value = ui.Select[FlagReasonModal](
            custom_id="admin:flag_value",
            options=[discord.SelectOption(label=label, value=key) for key, label in labels.items()],
        )
        self.reason: ui.TextInput[FlagReasonModal] = ui.TextInput(
            label="原因（會寫進稽核日誌，可以不填）",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=REASON_CHARS,
        )
        f = panel.flag_feature
        self.add_item(
            ui.Label(text=f"{f.label}：{FLAG_LAYERS[panel.flag_layer]}設成", component=self.value)
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        chosen = (self.value.values or [""])[0]
        if chosen not in FLAG_VALUES:
            await interaction.response.send_message("請選要設成什麼。", ephemeral=True)
            return
        await self._panel.apply_flag(
            interaction, FLAG_VALUES[chosen], self.reason.value.strip() or None
        )


class SitesModal(_StaffOnly, ui.Modal, title="來源順序"):
    """每一種一欄，一行一個網域；整份換成送出的內容。"""

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__()
        self._panel = panel
        self._before = panel.site_order
        self.fields: dict[Tier, ui.TextInput[SitesModal]] = {}
        for tier, (label, description) in SITE_TIERS.items():
            field = ui.TextInput[SitesModal](
                style=discord.TextStyle.paragraph,
                default="\n".join(getattr(panel.site_order, tier)) or None,
                placeholder="一行一個網域，例如 example.com；子網域也算",
                required=False,
                max_length=4000,
            )
            self.fields[tier] = field
            self.add_item(ui.Label(text=label, description=description, component=field))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        sites, panel = self._panel.home.sites, self._panel
        if await sites.current() != self._before:
            await interaction.response.send_message(
                "剛才有其他人改了來源順序，這次沒有儲存。請重新打開再改。", ephemeral=True
            )
            return
        try:
            order = SiteOrder(**{tier: parse_domains(f.value) for tier, f in self.fields.items()})
            changed = await sites.set(order, actor_id=interaction.user.id)
        except ValueError as exc:
            await interaction.response.send_message(f"沒有儲存：{exc}。", ephemeral=True)
            return
        _audit(interaction, "search_sites", changed=changed)
        panel.flag_note = (
            "✅ 來源順序已更新，下一次搜尋就生效。" if changed else "來源順序沒有變更。"
        )
        await panel.reload_flags()
        await interaction.response.edit_message(view=panel.render())


@dataclass(frozen=True, slots=True)
class PendingQuota:
    """要寫入的配額變更。"""

    scope: QuotaScope
    scope_id: int
    """全域是 0。"""
    item: QuotaKey
    value: float | None
    """None = 刪除覆寫、改回預設。"""
    reason: str | None


class QuotaConfirm(_StaffOnly, ui.LayoutView):
    """預算設成 0 = 停止服務，是危險操作：確認之後才寫入。"""

    def __init__(self, panel: AdminPanel, pending: PendingQuota) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel, self._pending = panel, pending
        confirm = ui.Button[QuotaConfirm](
            label="⛔ 確定設成 0", style=discord.ButtonStyle.danger, custom_id="admin:quota:confirm"
        )
        confirm.callback = self._confirm  # type: ignore[method-assign]
        cancel = ui.Button[QuotaConfirm](
            label="取消", style=discord.ButtonStyle.secondary, custom_id="admin:quota:cancel"
        )
        cancel.callback = self._cancel  # type: ignore[method-assign]
        place = choice_label(pending.scope, pending.item) + (
            "" if pending.scope == "global" else f" `{pending.scope_id}`"
        )
        text = f"### ⛔ 確定要把「{place}」設成 0 嗎？\n"
        if pending.reason:
            text += f"原因：{_clip(pending.reason, REASON_CHARS)}\n"
        who = "所有人" if pending.scope == "global" else "那個伺服器裡的人"
        text += (
            f"-# 預算 0 = 停止服務：{who}從下一個回合起都會收到額度用完的訊息，"
            "直到調高預算或刪除覆寫。"
        )
        self.add_item(
            ui.Container(
                ui.TextDisplay(text), ui.ActionRow(confirm, cancel), accent_color=theme.RED
            )
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        p = self._pending
        await self._panel.write_quota(interaction.user.id, p)
        await interaction.response.edit_message(
            view=notice(f"⛔ 已把 {choice_label(p.scope, p.item)} 設成 0（停止服務）。")
        )
        await self._panel.refresh()

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=notice("已取消，沒有變更。"))


class QuotaModal(_StaffOnly, ui.Modal, title="設定配額"):
    """選項目、填數值；數值留空 = 刪除覆寫，原因選填。`target` 是 None 時設定全域。"""

    def __init__(self, panel: AdminPanel, target: Target | None = None) -> None:
        super().__init__()
        self._panel = panel
        self._scope: QuotaScope = "global" if target is None else target.kind
        self._scope_id = 0 if target is None else target.id
        self.choice = ui.Select[QuotaModal](
            custom_id="admin:quota_choice",
            options=[
                discord.SelectOption(label=choice_label(self._scope, item), value=item.key)
                for item in quota_items(self._scope)
            ],
        )
        self.amount: ui.TextInput[QuotaModal] = ui.TextInput(
            label="0 = 不限制、不扣點（預算 0 = 停止服務）；留空 = 改回預設",
            required=False,
            max_length=12,
        )
        self.reason: ui.TextInput[QuotaModal] = ui.TextInput(
            label="原因（會寫進稽核日誌，可以不填）",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=REASON_CHARS,
        )
        self.add_item(ui.Label(text="要設定哪一項", component=self.choice))
        self.add_item(self.amount)
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        picked = (self.choice.values or [""])[0]
        item = next((k for k in quota_items(self._scope) if k.key == picked), None)
        if item is None:
            await interaction.response.send_message("⛔ 請選要設定哪一項。", ephemeral=True)
            return
        try:
            value = parse_quota_value(item, self.amount.value)
        except ValueError as exc:
            await interaction.response.send_message(f"⛔ {exc}", ephemeral=True)
            return
        reason = self.reason.value.strip() or None
        pending = PendingQuota(self._scope, self._scope_id, item, value, reason)
        await self._panel.apply_quota(interaction, pending)


class TargetModal(_StaffOnly, ui.Modal, title="查看 / 設定一個對象"):
    """選類型、填 ID；之後這一頁的操作都套用到它。"""

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__()
        self._panel = panel
        self.kind = ui.Select[TargetModal](
            custom_id="admin:target_kind",
            options=[
                discord.SelectOption(label=label, value=kind, default=kind == "user")
                for kind, label in BLOCK_KINDS.items()
            ],
        )
        self.target_id: ui.TextInput[TargetModal] = ui.TextInput(
            label="ID（也可以貼上 <@…>、<#…>）", max_length=40
        )
        self.add_item(ui.Label(text="類型", component=self.kind))
        self.add_item(self.target_id)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        kind: BlockKind = (self.kind.values or ["user"])[0]  # type: ignore[assignment]
        target = parse_id(self.target_id.value)
        if target is None:
            await interaction.response.send_message("請填 ID（數字）。", ephemeral=True)
            return
        await self._panel.show_target(interaction, Target(kind, target))


class BetaAddModal(_StaffOnly, ui.Modal, title="加入內測名單"):
    """內測名單只用來決定內測期間誰能用 bot（F10）；原因寫進稽核日誌，也顯示在清單上。"""

    def __init__(self, panel: AdminPanel, target: Target) -> None:
        super().__init__()
        self._panel, self._target = panel, target
        self.reason: ui.TextInput[BetaAddModal] = ui.TextInput(
            label="原因（會寫進稽核日誌）",
            style=discord.TextStyle.paragraph,
            max_length=REASON_CHARS,
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        kind: BetaKind = "guild" if self._target.kind == "guild" else "user"  # 頻道沒有內測名單
        target = self._target.id
        reason = self.reason.value.strip()
        if not reason:
            await interaction.response.send_message("請填原因。", ephemeral=True)
            return
        access = self._panel.home.access
        if any(e.kind == kind and e.target_id == target for e in await access.beta_list()):
            await interaction.response.send_message(
                f"{self._target.label} 已經在內測名單上，沒有變更。", ephemeral=True
            )
            return
        await access.add_beta(kind, target, actor_id=interaction.user.id, note=reason)
        await self._panel.done(interaction)


class BetaRemoveModal(_StaffOnly, ui.Modal, title="移出內測名單"):
    def __init__(self, panel: AdminPanel, target: Target) -> None:
        super().__init__()
        self._panel, self._target = panel, target
        self.reason: ui.TextInput[BetaRemoveModal] = ui.TextInput(
            label="原因（會寫進稽核日誌，可以不填）",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=REASON_CHARS,
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        kind: BetaKind = "guild" if self._target.kind == "guild" else "user"  # 頻道沒有內測名單
        target = self._target.id
        access = self._panel.home.access
        if not any(e.kind == kind and e.target_id == target for e in await access.beta_list()):
            await interaction.response.send_message(
                f"{self._target.label} 不在內測名單上，沒有變更。", ephemeral=True
            )
            return
        await access.remove_beta(
            kind, target, actor_id=interaction.user.id, reason=self.reason.value.strip() or None
        )
        await self._panel.done(interaction)


class BlockModal(_StaffOnly, ui.Modal, title="封鎖 / 冷卻"):
    """新增黑名單：冷卻分鐘數留空 = 永久封鎖。送出後還要再按一次確認（02 §3.0）。"""

    def __init__(self, panel: AdminPanel, target: Target) -> None:
        super().__init__()
        self._panel, self._target = panel, target
        self.reason: ui.TextInput[BlockModal] = ui.TextInput(
            label="原因（會寫進稽核日誌）",
            style=discord.TextStyle.paragraph,
            max_length=REASON_CHARS,
        )
        self.minutes: ui.TextInput[BlockModal] = ui.TextInput(
            label="冷卻分鐘數（留空 = 永久封鎖）", required=False, max_length=7
        )
        self.add_item(self.reason)
        self.add_item(self.minutes)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        kind, target = self._target.kind, self._target.id
        reason = self.reason.value.strip()
        try:
            minutes = parse_minutes(self.minutes.value)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        if not reason:
            await interaction.response.send_message("請填原因。", ephemeral=True)
            return
        # 不能封鎖 Developer，免得被鎖在外面
        if kind == "user" and await self._panel.home.access.role(target) != AccessRole.USER:
            await interaction.response.send_message(
                "不能封鎖 Developer，要先取消指派。", ephemeral=True
            )
            return
        confirm = BlockConfirm(self._panel, Pending(kind, target, reason, minutes))
        await interaction.response.send_message(view=confirm, ephemeral=True)


class UnblockModal(_StaffOnly, ui.Modal, title="解除封鎖"):
    def __init__(self, panel: AdminPanel, target: Target) -> None:
        super().__init__()
        self._panel, self._target = panel, target
        self.reason: ui.TextInput[UnblockModal] = ui.TextInput(
            label="原因（會寫進稽核日誌，可以不填）",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=REASON_CHARS,
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        kind, target = self._target.kind, self._target.id
        access = self._panel.home.access
        if not any(b.kind == kind and b.target_id == target for b in await access.blocks()):
            await interaction.response.send_message(
                f"{self._target.label} 不在目前的黑名單上。", ephemeral=True
            )
            return
        await access.remove_blacklist(
            kind, target, actor_id=interaction.user.id, reason=self.reason.value.strip() or None
        )
        await self._panel.done(interaction)


@dataclass(frozen=True, slots=True)
class Pending:
    """等二次確認的封鎖。"""

    kind: BlockKind
    target_id: int
    reason: str
    minutes: int | None
    """None = 永久。"""


class BlockConfirm(_StaffOnly, ui.LayoutView):
    """封鎖是危險操作：確認之後才寫進黑名單（02 §3.0）。已經在黑名單上時會覆蓋。"""

    def __init__(self, panel: AdminPanel, pending: Pending) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel, self._pending = panel, pending
        how = "永久封鎖" if pending.minutes is None else f"冷卻 {pending.minutes} 分鐘"
        confirm = ui.Button[BlockConfirm](
            label="⛔ 確定封鎖", style=discord.ButtonStyle.danger, custom_id="admin:block:confirm"
        )
        confirm.callback = self._confirm  # type: ignore[method-assign]
        cancel = ui.Button[BlockConfirm](
            label="取消", style=discord.ButtonStyle.secondary, custom_id="admin:block:cancel"
        )
        cancel.callback = self._cancel  # type: ignore[method-assign]
        text = (
            f"### ⛔ 確定要封鎖嗎？\n"
            f"{BLOCK_KINDS[pending.kind]} {_ref(pending.kind, pending.target_id)}：**{how}**\n"
            f"原因：{_clip(pending.reason, REASON_CHARS)}\n"
            "-# 他會立刻收到「已被停止使用」，直到冷卻結束或在 /admin 解除。"
        )
        self.add_item(
            ui.Container(
                ui.TextDisplay(text), ui.ActionRow(confirm, cancel), accent_color=theme.RED
            )
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        p, access = self._pending, self._panel.home.access
        until = None if p.minutes is None else access.now() + timedelta(minutes=p.minutes)
        await access.add_blacklist(
            p.kind, p.target_id, actor_id=interaction.user.id, reason=p.reason, until=until
        )
        await interaction.response.edit_message(view=notice("⛔ 已加入黑名單。"))
        await self._panel.reload_lists()
        await self._panel.refresh()

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=notice("已取消，沒有封鎖。"))


@dataclass(frozen=True, slots=True)
class Sanction:
    """等確認的審查處置。"""

    event: QueuedEvent
    minutes: int | None
    """None = 永久封鎖。"""
    reason: str


class CooldownModal(_StaffOnly, ui.Modal, title="⏳ 冷卻"):
    """人工冷卻：分鐘數與原因都必填；會蓋掉永久封鎖或縮短現有冷卻時，先問過（#138）。"""

    def __init__(self, panel: AdminPanel, event: QueuedEvent) -> None:
        super().__init__()
        self._panel, self._event = panel, event
        self.minutes: ui.TextInput[CooldownModal] = ui.TextInput(
            label="冷卻分鐘數", default="60", max_length=7
        )
        self.reason: ui.TextInput[CooldownModal] = ui.TextInput(
            label="原因（會寫進稽核日誌）",
            style=discord.TextStyle.paragraph,
            max_length=REASON_CHARS,
        )
        self.add_item(self.minutes)
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        reason = self.reason.value.strip()
        try:
            minutes = parse_minutes(self.minutes.value)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        if minutes is None or not reason:
            await interaction.response.send_message("請填冷卻分鐘數和原因。", ephemeral=True)
            return
        panel, event = self._panel, self._event
        access = panel.home.access
        current = next(
            (b for b in await access.blocks() if b.kind == "user" and b.target_id == event.user_id),
            None,
        )
        until = access.now() + timedelta(minutes=minutes)
        if current is not None and (current.until is None or current.until > until):
            # 會蓋掉永久封鎖，或把現有較長的冷卻縮短：先問過（#138）
            confirm = SanctionConfirm(
                panel, Sanction(event, minutes, reason), replaces=current.until or "permanent"
            )
            await interaction.response.send_message(view=confirm, ephemeral=True)
            return
        done, text = await panel.sanction(interaction, event, minutes, reason)
        await panel.sanctioned(interaction, done, text)


class PermanentBlockModal(_StaffOnly, ui.Modal, title="⛔ 封鎖"):
    """永久封鎖：填原因後還要再按一次確認（02 §3.0）。"""

    def __init__(self, panel: AdminPanel, event: QueuedEvent) -> None:
        super().__init__()
        self._panel, self._event = panel, event
        self.reason: ui.TextInput[PermanentBlockModal] = ui.TextInput(
            label="原因（會寫進稽核日誌）",
            style=discord.TextStyle.paragraph,
            max_length=REASON_CHARS,
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        reason = self.reason.value.strip()
        if not reason:
            await interaction.response.send_message("請填原因。", ephemeral=True)
            return
        confirm = SanctionConfirm(self._panel, Sanction(self._event, None, reason))
        await interaction.response.send_message(view=confirm, ephemeral=True)


class SanctionConfirm(_StaffOnly, ui.LayoutView):
    """永久封鎖的二次確認，以及人工冷卻要蓋掉永久封鎖、縮短現有冷卻時的確認；按了才寫入。

    `replaces`：冷卻要取代的現狀，`"permanent"` 或現有冷卻的結束時間；永久封鎖時是 `None`。
    """

    def __init__(
        self,
        panel: AdminPanel,
        sanction: Sanction,
        *,
        replaces: Literal["permanent"] | datetime | None = None,
    ) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel, self._sanction = panel, sanction
        event = sanction.event
        who = f"<@{event.user_id}> `{event.user_id}`"
        if replaces == "permanent":
            title = "### ⚠️ 目前是永久封鎖，確定改成冷卻？"
            how = f"冷卻 {sanction.minutes} 分鐘"
            tail = "原本的永久封鎖會被取代，冷卻結束後他就能再使用。"
            label = "確定改成冷卻"
        elif isinstance(replaces, datetime):
            title = "### ⚠️ 目前的冷卻比較長，確定縮短？"
            how = f"冷卻 {sanction.minutes} 分鐘"
            tail = (
                f"原本冷卻到 {replaces.astimezone(TAIPEI):%Y-%m-%d %H:%M}（台灣時間），"
                "會被取代成較短的冷卻。"
            )
            label = "確定縮短冷卻"
        else:
            title = "### ⛔ 確定要永久封鎖嗎？"
            how = "永久封鎖"
            tail = "他會立刻收到「已被停止使用」，直到在 /admin 解除。"
            label = "⛔ 確定封鎖"
        confirm = ui.Button[SanctionConfirm](
            label=label, style=discord.ButtonStyle.danger, custom_id="admin:sanction:confirm"
        )
        confirm.callback = self._confirm  # type: ignore[method-assign]
        cancel = ui.Button[SanctionConfirm](
            label="取消", style=discord.ButtonStyle.secondary, custom_id="admin:sanction:cancel"
        )
        cancel.callback = self._cancel  # type: ignore[method-assign]
        text = (
            f"{title}\n{who}：**{how}**\n原因：{_clip(sanction.reason, REASON_CHARS)}\n"
            f"-# {tail}事件 #{event.id} 會標為確認。"
        )
        self.add_item(
            ui.Container(
                ui.TextDisplay(text), ui.ActionRow(confirm, cancel), accent_color=theme.RED
            )
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        s = self._sanction
        _, text = await self._panel.sanction(interaction, s.event, s.minutes, s.reason)
        await interaction.response.edit_message(view=notice(text))
        await self._panel.refresh()

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=notice("已取消，沒有處置。"))


async def send_warning(interaction: discord.Interaction, user_id: int) -> bool:
    """私訊警告（固定文字、不觸發任何 @）。私訊不到（關閉私訊、封鎖 bot）回傳 `False`，
    只記錄、不重試。
    """
    try:
        user = await interaction.client.fetch_user(user_id)
        await user.send(WARNING_DM, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException as exc:
        log.warning("警告私訊失敗", status=exc.status)
        return False
    return True


async def show_excerpt(interaction: discord.Interaction, home: Home, event_id: int) -> None:
    """顯示原文片段，只有按的人看得到；解密和稽核在同一個交易裡。"""
    event = await home.moderation.get(event_id)
    if event is not None and event.target == "image":
        await _show_image(interaction, home, event_id)
        return
    change = Change(interaction.user.id, "moderation.view", f"moderation_event:{event_id}", None)
    text = await home.moderation.view_excerpt(event_id, change=change, now=home.access.now())
    if text is None:
        await interaction.response.send_message(EXCERPT_GONE, ephemeral=True)
        return
    _audit(interaction, "moderation_view", moderation_event=event_id)
    tail = "-# 使用者的內容（不可信），已寫進稽核日誌。"
    shown = f"### 👁 #{event_id} 原文\n{_verbatim(text)}\n{tail}"
    await interaction.response.send_message(
        view=notice(shown), ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
    )


async def _show_image(interaction: discord.Interaction, home: Home, event_id: int) -> None:
    """被擋的圖片（蓋上防雷）與一起送出的文字；圖片要上傳，先回應 interaction（#691）。"""
    await interaction.response.defer(ephemeral=True, thinking=True)
    actor, target, now = interaction.user.id, f"moderation_event:{event_id}", home.access.now()
    text = await home.moderation.view_excerpt(
        event_id, change=Change(actor, "moderation.view", target, None), now=now
    )
    image = await home.moderation.view_image(
        event_id, change=Change(actor, VIEW_IMAGE, target, None), now=now
    )
    _audit(interaction, "moderation_view", moderation_event=event_id, image=image is not None)
    view = notice(f"### 👁 #{event_id} 原文\n{_verbatim(text) if text else EXCERPT_GONE}")
    files = []
    if image is None:
        view.add_item(ui.TextDisplay(IMAGE_GONE))
    else:
        media_type, data = image
        name = f"blocked.{media_type.removeprefix('image/')}"
        files.append(discord.File(io.BytesIO(data), name))
        shown = discord.MediaGalleryItem(f"attachment://{name}", spoiler=True)
        view.add_item(ui.MediaGallery(shown))
    view.add_item(ui.TextDisplay("-# 使用者的內容（不可信），已寫進稽核日誌。"))
    await interaction.followup.send(
        view=view, files=files, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
    )


async def confirm_event(interaction: discord.Interaction, home: Home, event: QueuedEvent) -> bool:
    """標成確認（算一次違規），和稽核在同一個交易裡；已經被處理時回傳 `False`。"""
    change = Change(interaction.user.id, "moderation.resolve", f"moderation_event:{event.id}", None)
    done = await home.moderation.resolve(
        event.id, expected="pending", status="confirmed", change=change, now=home.access.now()
    )
    _audit(
        interaction,
        "moderation_resolve",
        moderation_event=event.id,
        status="confirmed",
        done=done,
    )
    return done


async def clear_event(
    interaction: discord.Interaction, violations: ViolationRecorder, event: QueuedEvent
) -> str:
    """把事件標成誤判並私訊本人，回傳給審核的人看的結果。要先回應 interaction（#598）。"""
    cleared = await violations.false_positive(event.id, actor_id=interaction.user.id)
    if cleared is None:
        return RESOLVED_ELSEWHERE
    delivered = await _send_dm(interaction, event.user_id, notice(cleared_text(event, cleared)))
    _audit(
        interaction,
        "moderation_resolve",
        moderation_event=event.id,
        status="false_positive",
        lifted=cleared.lifted,
        delivered=delivered,
    )
    note = f"✅ 事件 #{event.id} 標為誤判"
    if cleared.lifted:
        note += "，並解除了自動冷卻"
    elif cleared.blocked:
        note += "；他目前仍在冷卻或封鎖中，沒有解除"
    if delivered:
        return f"{note}。已私訊告訴 <@{event.user_id}>。"
    return f"{note}。⚠️ 私訊不到 <@{event.user_id}>（可能關閉了私訊），他不知道已經更正。"


def cleared_text(event: QueuedEvent, cleared: Cleared) -> str:
    """誤判的私訊：附他自己寫的原文，才知道是哪一則（Leo 2026-12-24 決定）。
    被擋的回答與生圖提示詞不附，只附他當時的提問。"""
    lines = [f"✅ 你 {stamp(event)} 在{place(event)}的內容被誤判擋下，已經更正，不會計入違規。"]
    words = own_words(event.target, cleared.excerpt)
    # 2026-12-30 之前的圖片事件是 `target=input`、片段只有附件編號
    if event.target == "image" or (words is not None and IMAGE_EXCERPT.fullmatch(words)):
        lines.append(CLEARED_IMAGE_AGAIN if cleared.released else CLEARED_IMAGE)
        words = None
    sent = event.target in ("input", "link")
    whole = sent and words is not None and fully_shown(words)
    if words is not None:
        if not sent:
            title = "你當時的提問（只附最後一段）："
        else:
            name = "連結的內容" if event.target == "link" else "原文"
            title = f"{name}：" if whole else f"{name}（只附前 {len(words)} 字）："
        lines += [title, _verbatim(words)]
    if cleared.blocked:
        lines.append(CLEARED_STILL_BLOCKED)
    else:
        if not cleared.released:
            lines.append(CLEARED_AGAIN if whole else CLEARED_RETRY)
    return "\n".join(lines)


def _verbatim(text: str) -> str:
    """使用者的內容放進程式碼區塊原樣顯示。相鄰的反引號之間都塞零寬空白：
    不管幾個連在一起，都湊不成三個。"""
    body = re.sub(r"(?<=`)(?=`)", "\u200b", text)
    return f"```\n{body}\n```"


async def _send_dm(interaction: discord.Interaction, user_id: int, view: ui.LayoutView) -> bool:
    try:
        user = await interaction.client.fetch_user(user_id)
        await user.send(view=view, allowed_mentions=discord.AllowedMentions.none())
    except DISCORD_ERRORS as exc:
        log.warning("誤判通知私訊失敗", status=reason(exc))
        return False
    return True


def working(
    catalog: Catalog,
    chain: Sequence[int],
    *,
    off: Callable[[ModelRecord], bool] = lambda m: False,
) -> bool:
    """`chain` 裡有沒有能用的模型：模型與供應商都啟用、主機上有金鑰，而且不是 `off` 要停用的。"""
    return any(
        (m := catalog.model(i)) is not None
        and catalog.usable(m)
        and len(catalog.key_pool(m.provider_id)) > 0
        and not off(m)
        for i in chain
    )


def turn_buttons(
    prefix: str,
    page: int,
    pages: int,
    turn: Callable[[int, discord.Interaction], Coroutine[Any, Any, None]],
) -> ui.ActionRow[Any]:
    """選單的「上一頁／下一頁」；`turn` 收到 -1 或 1。"""
    prev = ui.Button[Any](label="◀ 上一頁", custom_id=f"{prefix}_prev", disabled=page == 0)
    nxt = ui.Button[Any](label="▶ 下一頁", custom_id=f"{prefix}_next", disabled=page >= pages - 1)
    prev.callback = functools.partial(turn, -1)  # type: ignore[method-assign]
    nxt.callback = functools.partial(turn, 1)  # type: ignore[method-assign]
    return ui.ActionRow(prev, nxt)


class RolesView(_StaffOnly, ui.LayoutView):
    """🎭 每個角色選主要模型與備援；改完立刻生效（Router 與審查器每次都讀目錄）。"""

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel = panel
        self._page = 0
        """超過 25 個模型時選單顯示第幾頁；所有角色一起換頁。"""
        self._note = ""
        """🧪 測試審查的結果。"""
        self.render()

    def _backups(self, role: str, chosen: Sequence[int] = ()) -> list[discord.SelectOption]:
        """這個角色可以選的備援（所有頁）。"""
        catalog = self._panel.catalog
        return role_options(catalog, role, chosen, exclude=catalog.role_ids(role)[0])

    def render(self) -> "RolesView":
        self.clear_items()
        catalog = self._panel.catalog
        items: list[ui.Item[RolesView]] = [
            ui.TextDisplay(
                "### 🎭 角色\n備援依選單裡的順序（模型目錄的順序）。\n"
                "-# 背景工作是整理記憶與研究，可以選便宜的模型；不選就跟著聊天模型。"
                "審查沒有可用的模型時，所有訊息都會被擋下。"
            )
        ]
        pages = 1
        for role, label in ROLES.items():
            chain = catalog.role_ids(role)
            if keyless := [
                catalog.label(m)
                for m in catalog.role(role)
                if not len(catalog.key_pool(m.provider_id))
            ]:
                names = "、".join(keyless)[:200]
                items.append(ui.TextDisplay(f"⚠️ {label}：{names} 沒有金鑰，輪到時會失敗。"))
            if blind := [catalog.label(m) for m in catalog.role(role) if not fits(role, m)]:
                names = "、".join(blind)[:200]
                items.append(ui.TextDisplay(f"⚠️ {label}：{names} 沒有開「看圖」，會跳過。"))
            kinds = " 或 ".join(ROLE_KINDS[role])
            primary = role_options(catalog, role, chain[:1])
            if not primary:
                need = "能看圖的 chat 或專用審查" if role == "moderation_image" else kinds
                items.append(ui.TextDisplay(f"{label}：沒有可用的模型，要新增{need}模型。"))
                continue
            optional = role == "fast"
            title = f"{label}：主要模型" + ("（不選 = 跟著聊天）" if optional else "")
            pages = max(pages, page_count(len(primary)))
            pick = ui.Select[RolesView](
                placeholder=self._placeholder(title, primary),
                options=on_page(primary, self._page),
                min_values=0 if optional else 1,
                custom_id=f"admin:role:{role}",
            )
            pick.callback = functools.partial(self._primary, role)  # type: ignore[method-assign]
            items.append(ui.ActionRow(pick))
            backups = self._backups(role, chain[1:]) if chain else []
            if backups:
                shown = on_page(backups, self._page)
                more = ui.Select[RolesView](
                    placeholder=self._placeholder(f"{label}：備援（可以不選）", backups),
                    options=shown,
                    min_values=0,
                    max_values=len(shown),
                    custom_id=f"admin:fallback:{role}",
                )
                more.callback = functools.partial(self._fallbacks, role)  # type: ignore[method-assign]
                items.append(ui.ActionRow(more))
        if pages > 1:
            items.append(turn_buttons("admin:roles", self._page, pages, self._turn))
        if self._note:
            items.append(ui.TextDisplay(self._note))
        test = ui.Button[RolesView](label="🧪 測試文字審查", custom_id="admin:roles:test_review")
        test.callback = self._test_review  # type: ignore[method-assign]
        image = ui.Button[RolesView](
            label="🧪 測試圖片審查", custom_id="admin:roles:test_image_review"
        )
        image.callback = self._test_image_review  # type: ignore[method-assign]
        items.append(ui.ActionRow(test, image))
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))
        return self

    async def _test_review(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()  # 每個模型都要呼叫一次，可能超過 3 秒
        self._note = await probe_review(self._panel.home.review_chain())
        await interaction.edit_original_response(view=self.render())

    async def _test_image_review(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        self._note = await probe_image_review(self._panel.home.image_review_chain())
        await interaction.edit_original_response(view=self.render())

    def _placeholder(self, label: str, options: Sequence[discord.SelectOption]) -> str:
        pages = page_count(len(options))
        return label if pages == 1 else f"{label}（{min(self._page + 1, pages)} / {pages}）"

    async def _turn(self, step: int, interaction: discord.Interaction) -> None:
        self._page = max(0, self._page + step)
        await interaction.response.edit_message(view=self.render())

    async def _primary(self, role: str, interaction: discord.Interaction) -> None:
        if not (picked := _values(interaction)):  # 只有背景工作可以不選
            await self._save(interaction, role, [])
            return
        first = int(picked[0])
        if self._panel.catalog.model(first) is None:  # 畫面開著的時候被刪除了
            await interaction.response.edit_message(view=self.render())
            return
        rest = [i for i in self._panel.catalog.role_ids(role)[1:] if i != first]
        await self._save(interaction, role, [first, *rest])

    async def _fallbacks(self, role: str, interaction: discord.Interaction) -> None:
        catalog = self._panel.catalog
        first, *old = catalog.role_ids(role)
        picked = {int(v) for v in _values(interaction)}
        # 不在這一頁選單裡的備援（停用中、或在其他頁）使用者沒有機會取消，要保留
        options = self._backups(role)
        listed = {int(o.value) for o in on_page(options, self._page)}
        picked |= {i for i in old if i not in listed}
        rest = [int(o.value) for o in options if int(o.value) in picked]
        kept = [i for i in old if catalog.model(i) and i in picked and i not in rest]
        await self._save(interaction, role, [first, *rest, *kept])

    async def _save(self, interaction: discord.Interaction, role: str, chain: list[int]) -> None:
        catalog = self._panel.catalog
        if chain and not working(catalog, chain):
            # 存了會讓這個角色完全無法使用；moderation 會 fail-closed，bot 拒絕處理所有訊息
            await interaction.response.send_message(
                "⚠️ 這些模型的供應商在主機上都沒有金鑰，存了這個角色會無法使用，所以沒有儲存。"
                "請先用 🔑 金鑰貼上，或放進主機的 `.env` 並重啟。",
                ephemeral=True,
            )
            return
        if await catalog.set_role(role, chain, actor_id=interaction.user.id):
            models = [m.model_id for i in chain if (m := catalog.model(i)) is not None]
            _audit(interaction, "role_set", role=role, models=models)
        self._note = ""  # 測試結果是舊的設定，不要留在畫面上
        await interaction.response.edit_message(view=self.render())
        await self._panel.refresh()


class ManageView(_StaffOnly, ui.LayoutView):
    """✏️ 管理一個供應商的模型（05 §2、#652）：選模型後改名稱、價格、啟用 / 停用、刪除；
    chat 模型另外可以改能力（`reasoning`、`vision`，選了就存）、倍率與等級。

    每次都從目錄讀目前的值；寫進 DB 後重新載入，不用重啟就生效。
    """

    def __init__(self, panel: AdminPanel, provider_id: int, model_id: int | None = None) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel, self._provider_id, self._model_id = panel, provider_id, model_id
        self._page = 0
        self._note = ""
        self._deleting = False
        """按了刪除、等二次確認。"""
        self._tiers: list[TierInfo] = []
        """選了模型之後才讀，顯示最低等級的名稱。"""
        self.render()

    def render(self) -> "ManageView":
        self.clear_items()
        catalog = self._panel.catalog
        provider = catalog.provider(self._provider_id)
        assert provider is not None  # 供應商不能刪除
        models = catalog.models(provider.id)
        model = None if self._model_id is None else catalog.model(self._model_id)
        lines = [f"### ✏️ {provider.name}　{'🟢 啟用中' if provider.enabled else '⚫ 已停用'}"]
        if self._note:
            lines.append(self._note)
        if model is not None:
            lines += self._model_lines(model)
        elif not models:
            lines.append("還沒有模型，請用 ➕ 新增模型。")
        items: list[ui.Item[ManageView]] = [ui.TextDisplay("\n".join(lines))]
        if models:
            pages = page_count(len(models))
            where = f"（{self._page + 1} / {pages}）" if pages > 1 else ""
            pick = ui.Select[ManageView](
                placeholder=f"選要管理的模型{where}",
                options=[
                    discord.SelectOption(
                        label=f"{'🟢' if m.enabled else '⚫'} {m.display_name}"[:100],
                        value=str(m.id),
                        description=_clip(f"{m.kind} · {m.model_id}", 100),
                        default=m.id == self._model_id,
                    )
                    for m in on_page(models, self._page)
                ],
                custom_id="admin:manage_model",
            )
            pick.callback = self._picked  # type: ignore[method-assign]
            items.append(ui.ActionRow(pick))
            if pages > 1:
                items.append(turn_buttons("admin:manage", self._page, pages, self._turn))
        if model is not None:
            if model.kind == "chat":
                items += self._capability_rows(model)
            items.append(self._model_buttons(model))
        items.append(
            self._buttons(
                (
                    f"{'⚫ 停用' if provider.enabled else '🟢 啟用'}整個供應商",
                    "provider_enabled",
                    self._toggle_provider,
                )
            )
        )
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))
        return self

    def _model_lines(self, model: ModelRecord) -> list[str]:
        lines = [
            f"**{model.display_name}** `{model.model_id}` · {model.kind}"
            f" · {'🟢 啟用中' if model.enabled else '⚫ 已停用'}",
            f"價格（輸入 / 輸出 / 快取）：{prices_text(model) or '未填，不計入預算'}",
        ]
        if model.kind == "chat":
            lines += [
                f"能力：{capability_summary(model.capabilities) or '沒有設定'}",
                price_text(model, self._tiers),
                "-# 思考：不思考（不送強度）、一律思考（關不掉）、可切換（照 /設定 的強度）。"
                "倍率與最低等級只有正式計費時有作用。",
            ]
        elif model.kind == "moderation" and not is_safety_guard(model.model_id):
            lines.append("-# 現在只能當審查員。改成 chat 就能同時聊天，也能設定看圖。")
        if self._deleting:
            lines.append(
                "🗑️ **確定要刪除這個模型嗎？** 不能復原，要用時得重新新增。"
                "選了它的使用者會改回預設模型，用量紀錄會保留。"
            )
        return lines

    def _capability_rows(self, model: ModelRecord) -> list[ui.Item["ManageView"]]:
        caps = {**CAPABILITY_DEFAULTS, **model.capabilities}
        reasoning = ui.Select[ManageView](
            placeholder="💭 思考",
            options=[
                discord.SelectOption(
                    label=f"思考：{label}", value=value, default=value == caps["reasoning"]
                )
                for value, label in REASONING.items()
            ],
            custom_id="admin:capability_reasoning",
        )
        reasoning.callback = functools.partial(self._set, "reasoning")  # type: ignore[method-assign]
        vision = ui.Select[ManageView](
            placeholder="👁 看圖",
            options=[
                discord.SelectOption(
                    label=f"看圖：{label}", value=str(on), default=on == bool(caps["vision"])
                )
                for on, label in VISION.items()
            ],
            custom_id="admin:capability_vision",
        )
        vision.callback = functools.partial(self._set, "vision")  # type: ignore[method-assign]
        return [ui.ActionRow(reasoning), ui.ActionRow(vision)]

    def _model_buttons(self, model: ModelRecord) -> ui.ActionRow["ManageView"]:
        if self._deleting:
            return self._buttons(
                ("🗑️ 確定刪除", "delete_confirm", self._delete),
                ("取消", "delete_cancel", self._show),
            )
        buttons = [("✏️ 名稱與價格…", "edit", self._edit)]
        if model.kind == "chat":
            buttons.append(("💳 倍率與等級…", "price", self._price))
            buttons.append(("🛡️ 改成只審查", "kind", self._toggle_kind))
        elif model.kind == "moderation" and not is_safety_guard(model.model_id):
            buttons.append(("💬 改成 chat", "kind", self._toggle_kind))
        return self._buttons(
            *buttons,
            ("⚫ 停用" if model.enabled else "🟢 啟用", "enabled", self._toggle_model),
            ("🗑️ 刪除…", "delete", self._ask_delete),
        )

    def _buttons(
        self, *buttons: tuple[str, str, Callable[[discord.Interaction], Awaitable[None]]]
    ) -> ui.ActionRow["ManageView"]:
        row = ui.ActionRow[ManageView]()
        for label, action, callback in buttons:
            style = discord.ButtonStyle
            button = ui.Button[ManageView](
                label=label,
                style=style.danger if action == "delete_confirm" else style.secondary,
                custom_id=f"admin:manage:{action}",
            )
            button.callback = callback  # type: ignore[assignment, method-assign]
            row.add_item(button)
        return row

    async def _turn(self, step: int, interaction: discord.Interaction) -> None:
        self._page = max(0, self._page + step)
        await interaction.response.edit_message(view=self.render())

    async def _picked(self, interaction: discord.Interaction) -> None:
        self._model_id = int(_selected(interaction))
        await self._show(interaction)

    async def _show(self, interaction: discord.Interaction, note: str = "") -> None:
        """重畫這個視窗；離開刪除的確認。"""
        self._note, self._deleting = note, False
        self._tiers = await self._panel.home.billing.tiers()
        await interaction.response.edit_message(view=self.render())

    async def _saved(self, interaction: discord.Interaction, note: str = "") -> None:
        """改完之後：重畫這個視窗與模型頁。"""
        await self._show(interaction, note)
        await self._panel.refresh()

    async def _current(self, interaction: discord.Interaction) -> ModelRecord | None:
        """選好的模型；開著的時候被刪掉了就說明並重畫。"""
        assert self._model_id is not None
        model = self._panel.catalog.model(self._model_id)
        if model is None:
            await self._show(interaction, "⚠️ 這個模型已經被刪除。")
        return model

    async def _edit(self, interaction: discord.Interaction) -> None:
        if (model := await self._current(interaction)) is not None:
            modal = EditModelModal(self._panel, model, self._saved)
            await interaction.response.send_modal(modal)

    async def _price(self, interaction: discord.Interaction) -> None:
        if (model := await self._current(interaction)) is not None:
            tiers = await self._panel.home.billing.tiers()
            await interaction.response.send_modal(
                PriceModal(self._panel.catalog, model, tiers, self.interaction_check, self._show)
            )

    async def _set(self, key: str, interaction: discord.Interaction) -> None:
        if (model := await self._current(interaction)) is None:
            return
        raw = _selected(interaction)
        value: str | bool = raw if key == "reasoning" else raw == "True"
        old = {**CAPABILITY_DEFAULTS, **model.capabilities}[key]
        if await self._panel.catalog.set_capability(
            model.id, key, value, actor_id=interaction.user.id
        ):
            _audit(
                interaction,
                "model_capability",
                model=model.model_id,
                capability=key,
                old=old,
                new=value,
            )
        await self._saved(interaction)

    async def _toggle_kind(self, interaction: discord.Interaction) -> None:
        if (model := await self._current(interaction)) is None:
            return
        kind = "moderation" if model.kind == "chat" else "chat"
        used = await self._panel.catalog.set_kind(model.id, kind, actor_id=interaction.user.id)
        if used:
            names = "、".join(ROLES[role] for role in used)
            await self._show(
                interaction, f"⚠️ 沒有改：它還在當「{names}」，請先在 🎭 角色換掉（含備援）。"
            )
            return
        _audit(interaction, "model_kind", model=model.model_id, old=model.kind, new=kind)
        await self._saved(interaction)

    async def _toggle_model(self, interaction: discord.Interaction) -> None:
        if (model := await self._current(interaction)) is None:
            return
        if model.enabled and await self._panel.stops_moderation(
            interaction, lambda m: m.id == model.id
        ):
            return
        enabled = not model.enabled
        if await self._panel.catalog.set_model_enabled(
            model.id, enabled, actor_id=interaction.user.id
        ):
            _audit(interaction, "model_enabled", model=model.model_id, enabled=enabled)
        await self._saved(interaction)

    async def _toggle_provider(self, interaction: discord.Interaction) -> None:
        provider = self._panel.catalog.provider(self._provider_id)
        assert provider is not None
        if provider.enabled and await self._panel.stops_moderation(
            interaction, lambda m: m.provider_id == provider.id
        ):
            return
        enabled = not provider.enabled
        if await self._panel.catalog.set_provider_enabled(
            provider.id, enabled, actor_id=interaction.user.id
        ):
            _audit(interaction, "provider_enabled", provider=provider.name, enabled=enabled)
        await self._saved(interaction)

    async def _ask_delete(self, interaction: discord.Interaction) -> None:
        self._note, self._deleting = "", True
        await interaction.response.edit_message(view=self.render())

    async def _delete(self, interaction: discord.Interaction) -> None:
        if (model := await self._current(interaction)) is None:
            return
        used = await self._panel.catalog.delete_model(model.id, actor_id=interaction.user.id)
        if used:
            names = "、".join(ROLES.get(role, role) for role in used)
            await self._show(
                interaction, f"⚠️ 沒有刪除：它還在當「{names}」，請先在 🎭 角色換掉（含備援）。"
            )
            return
        _audit(interaction, "model_deleted", model=model.model_id)
        self._model_id = None
        await self._saved(interaction, f"✅ 已刪除 **{model.display_name}**。")


class EditModelModal(_StaffOnly, ui.Modal, title="名稱與價格"):
    def __init__(
        self,
        panel: AdminPanel,
        model: ModelRecord,
        saved: Callable[[discord.Interaction], Awaitable[None]],
    ) -> None:
        super().__init__()
        self._panel, self._model, self._saved = panel, model, saved
        self.display_name: ui.TextInput[EditModelModal] = ui.TextInput(
            label="顯示名稱", default=model.display_name, max_length=100
        )
        self.prices: ui.TextInput[EditModelModal] = ui.TextInput(
            label=PRICE_LABEL,
            placeholder=PRICE_HINT,
            default=prices_text(model) or None,
            required=False,
        )
        self.add_item(self.display_name)
        self.add_item(self.prices)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        name = self.display_name.value.strip()
        if not name:
            await interaction.response.send_message("名稱不能是空白。", ephemeral=True)
            return
        try:
            prices = parse_prices(self.prices.value)
        except ValueError as exc:
            await interaction.response.send_message(f"價格格式不對：{exc}", ephemeral=True)
            return
        if await self._panel.catalog.edit_model(
            self._model.id, name, prices, actor_id=interaction.user.id
        ):
            _audit(interaction, "model_edited", model=self._model.model_id)
        await self._saved(interaction)


class QueueUserModal(_StaffOnly, ui.Modal, title="🔍 指定使用者"):
    """審查頁只看某個人的事件（#207）。"""

    user_id: ui.TextInput["QueueUserModal"] = ui.TextInput(
        label="使用者 ID", max_length=40, placeholder="123456789012345678"
    )

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__()
        self._panel = panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        target = parse_id(self.user_id.value)
        if target is None:
            await interaction.response.send_message("請填使用者 ID（數字）。", ephemeral=True)
            return
        await self._panel.show_user(interaction, target)


class ProviderModal(_StaffOnly, ui.Modal, title="新增供應商"):
    name: ui.TextInput["ProviderModal"] = ui.TextInput(label="名稱", max_length=50)
    base_url: ui.TextInput["ProviderModal"] = ui.TextInput(
        label="Base URL（OpenAI 相容）", placeholder="https://api.example.com/v1"
    )
    key_env: ui.TextInput["ProviderModal"] = ui.TextInput(
        label="放金鑰的環境變數名稱（不是金鑰）",
        max_length=64,
        placeholder="QWEN_API_KEYS",
    )

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__()
        self._panel = panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        name, base_url, key_env = (
            self.name.value.strip(),
            self.base_url.value.strip(),
            self.key_env.value.strip(),
        )
        if not base_url.startswith("https://"):
            await interaction.response.send_message("Base URL 要用 https://。", ephemeral=True)
            return
        if not KEY_ENV_NAME.fullmatch(key_env):
            await interaction.response.send_message(
                "環境變數名稱只能有大寫英文、數字和底線，而且要以 `_API_KEY` 或 `_API_KEYS` "
                "結尾（例如 `QWEN_API_KEYS`）。"
                "請填名稱，金鑰本身放在主機的 `.env`。",
                ephemeral=True,
            )
            return
        try:
            await self._panel.catalog.add_provider(
                NewProvider(name, ADAPTER, base_url, key_env, ()), actor_id=interaction.user.id
            )
        except IntegrityError:
            await interaction.response.send_message(f"已經有叫「{name}」的供應商。", ephemeral=True)
            return
        _audit(interaction, "provider_added", provider=name, base_url=base_url, key_env=key_env)
        # 從 ➕ 新增供應商的選單開的：選單換成完成訊息，主面板另外更新
        done = ui.LayoutView()
        done.add_item(ui.TextDisplay(f"✅ 已新增 **{name}**，接著用 ➕ 新增模型。"))
        await interaction.response.edit_message(view=done)
        await self._panel.refresh()


def _balance_text(item: Balance) -> str:
    if item.remaining is None:
        return f"未設定金鑰上限，已用 {item.used} {item.unit}"
    limit = f" / {item.limit}" if item.limit is not None else ""
    reset = f"（{item.reset}重置）" if item.reset else ""
    return f"剩餘 {item.remaining}{limit} {item.unit}{reset}"


async def balance_pages(catalog: Catalog, provider: ProviderRecord) -> list[str]:
    rows = await catalog.key_pool(provider.id).balances(provider.base_url)
    if rows is None:
        return ["這家不提供查詢。"]
    if not rows:
        return ["這家尚未設定金鑰。"]
    pages = []
    page = ""
    for suffix, result in rows:
        detail = (
            f"查詢失敗（{result}）"
            if isinstance(result, str)
            else "、".join(_balance_text(item) for item in result)
        )
        line = f"\n- `…{suffix}` {detail}"
        if len(page) + len(line) > 1600:
            pages.append(page)
            page = ""
        page += line
    pages.append(page)
    return [f"### 💰 {provider.name}（{i}/{len(pages)}）{body}" for i, body in enumerate(pages, 1)]


class ProviderPick(_StaffOnly, ui.LayoutView):
    """選供應商：🔍 新增模型的第一步，或 🧪 測試（結果顯示在選單上方，可以接著測下一個）。"""

    def __init__(
        self,
        panel: AdminPanel,
        providers: list[ProviderRecord],
        *,
        purpose: Literal["explore", "test", "keys", "manage", "balance"] = "explore",
        pages: list[str] | None = None,
        page: int = 0,
        note: str = "",
    ) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel, self._purpose, self._list = panel, purpose, providers
        self._providers = {p.id: p for p in providers}
        placeholder, custom_id = {
            "explore": ("要在哪個供應商底下新增模型？", "admin:pick_provider"),
            "test": ("要測試哪個供應商？", "admin:test_provider"),
            "balance": ("要查哪個供應商的額度？", "admin:balance_provider"),
            "keys": ("要設定哪個供應商的金鑰？", "admin:keys_provider"),
            "manage": ("要管理哪個供應商的模型？", "admin:manage_provider"),
        }[purpose]
        select = ui.Select[ProviderPick](
            placeholder=placeholder,
            custom_id=custom_id,
            options=[
                discord.SelectOption(label=p.name[:100], value=str(p.id))
                for p in providers[:MAX_OPTIONS]
            ],
        )
        select.callback = self._picked  # type: ignore[method-assign]
        if pages:
            note = pages[page]
        items: list[ui.Item[ProviderPick]] = [ui.TextDisplay(note)] if note else []
        if pages and len(pages) > 1:

            async def move(interaction: discord.Interaction, *, target: int) -> None:
                view = ProviderPick(panel, providers, purpose="balance", pages=pages, page=target)
                await interaction.response.edit_message(view=view)

            prev = ui.Button[ProviderPick](label="上一頁", disabled=page == 0)
            nxt = ui.Button[ProviderPick](label="下一頁", disabled=page == len(pages) - 1)
            prev.callback = functools.partial(move, target=page - 1)  # type: ignore[method-assign]
            nxt.callback = functools.partial(move, target=page + 1)  # type: ignore[method-assign]
            items.append(ui.ActionRow(prev, nxt))
        self.add_item(ui.Container(*items, ui.ActionRow(select), accent_color=theme.SLATE_BLUE))

    async def _picked(self, interaction: discord.Interaction) -> None:
        provider = self._providers[int(_selected(interaction))]
        if self._purpose == "keys":
            await interaction.response.send_modal(KeysModal(self._panel, provider))
            return
        if self._purpose == "manage":
            await interaction.response.edit_message(view=ManageView(self._panel, provider.id))
            return
        await interaction.response.defer()
        if self._purpose == "balance":
            pages = await balance_pages(self._panel.catalog, provider)
            view = ProviderPick(self._panel, self._list, purpose="balance", pages=pages)
            await interaction.edit_original_response(view=view)
            return
        if self._purpose == "test":
            note = await probe(self._panel.catalog, provider)
            view = ProviderPick(self._panel, self._list, purpose="test", note=note)
            await interaction.edit_original_response(view=view)
            return
        await interaction.edit_original_response(view=await explore_view(self._panel, provider))


async def explore_view(panel: AdminPanel, provider: ProviderRecord, done: str = "") -> "ModelPick":
    """列出供應商 `/models` 的模型讓人選；取不到時只能手動輸入。`done` 放在說明最前面。"""
    try:
        found = await panel.discover(provider)
        note = f"從 `/models` 找到 {len(found)} 個模型。"
    except ProviderError as exc:
        found, note = [], f"⚠️ 取得模型清單失敗（{exc}），可以手動輸入模型 ID。"
    return ModelPick(panel, provider, found, done + note)


class VendorPick(_StaffOnly, ui.LayoutView):
    """➕ 新增供應商：選內建廠商（base URL 與金鑰名稱自動帶入），或「其他」自己填（#104）。"""

    def __init__(self, panel: AdminPanel) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel = panel
        later = "、".join(v.label for v in VENDORS if v.adapter is None)
        select = ui.Select[VendorPick](
            placeholder="要新增哪一家？",
            options=vendor_options(panel.catalog),
            custom_id="admin:vendor",
        )
        select.callback = self._picked  # type: ignore[method-assign]
        self.add_item(
            ui.Container(
                # 適配器都做好時沒有「之後支援」的廠商，不顯示這行
                ui.TextDisplay(
                    "### ➕ 新增供應商" + (f"\n-# 之後支援：{later}。" if later else "")
                ),
                ui.ActionRow(select),
                accent_color=theme.SLATE_BLUE,
            )
        )

    async def _picked(self, interaction: discord.Interaction) -> None:
        name = _selected(interaction)
        if name == CUSTOM:
            await interaction.response.send_modal(ProviderModal(self._panel))
            return
        vendor = next(v for v in VENDORS if v.name == name)
        assert vendor.adapter is not None
        await interaction.response.defer()
        catalog = self._panel.catalog
        provider_id = await catalog.add_provider(
            NewProvider(
                vendor.name,
                vendor.adapter,
                vendor.base_url,
                vendor.key_env,
                (),
                extra={"price_schedule": vendor.price_schedule},
            ),
            actor_id=interaction.user.id,
        )
        _audit(interaction, "provider_added", provider=vendor.name, key_env=vendor.key_env)
        await self._panel.refresh()
        provider = catalog.provider(provider_id)
        assert provider is not None
        done = f"✅ 已新增 **{vendor.label}**。"
        if not len(catalog.key_pool(provider_id)):
            view = ui.LayoutView()
            view.add_item(
                ui.TextDisplay(
                    f"{done}還沒有金鑰：用 🔑 金鑰貼上，或把 `{vendor.key_env}` 放進主機的 "
                    "`.env` 並重啟，再用 ➕ 新增模型。"
                )
            )
            await interaction.edit_original_response(view=view)
            return
        # 有金鑰就直接列出模型：順便確認金鑰能用（/models 失敗會顯示原因）
        await interaction.edit_original_response(
            view=await explore_view(self._panel, provider, done)
        )


class ModelPick(_StaffOnly, ui.LayoutView):
    """➕ 新增模型的第二步：從 `/models` 的清單選，或手動輸入。"""

    def __init__(
        self,
        panel: AdminPanel,
        provider: ProviderRecord,
        found: list[Discovered],
        note: str,
        keyword: str = "",
    ) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._panel, self._provider, self._found = panel, provider, found
        existing = {m.model_id for m in panel.catalog.models(provider.id)}
        options = pick_options(found, existing, keyword)
        hint = f"（篩選：{keyword}）" if keyword else ""
        items: list[ui.Item[ModelPick]] = [
            ui.TextDisplay(f"**{provider.name}**：{note}{hint}\n列出還沒加入的前 25 個。")
        ]
        if options:
            select = ui.Select[ModelPick](
                placeholder="選一個模型", options=options, custom_id="admin:pick_model"
            )
            select.callback = self._picked  # type: ignore[method-assign]
            items.append(ui.ActionRow(select))
        manual = ui.Button[ModelPick](
            label="✏️ 手動輸入", style=discord.ButtonStyle.secondary, custom_id="admin:manual"
        )
        manual.callback = self._manual  # type: ignore[method-assign]
        buttons: list[ui.Button[ModelPick]] = [manual]
        if found:
            search = ui.Button[ModelPick](
                label="🔎 篩選", style=discord.ButtonStyle.secondary, custom_id="admin:search"
            )
            search.callback = self._search  # type: ignore[method-assign]
            buttons.insert(0, search)
        items.append(ui.ActionRow(*buttons))
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))

    async def _picked(self, interaction: discord.Interaction) -> None:
        model_id = _selected(interaction)
        found = next((d for d in self._found if d.model_id[:100] == model_id), None)
        await interaction.response.send_modal(
            ModelModal(self._panel, self._provider, found or Discovered(model_id))
        )

    async def _manual(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ModelModal(self._panel, self._provider, None))

    async def _search(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(SearchModal(self))

    def filtered(self, keyword: str) -> "ModelPick":
        note = f"從 `/models` 找到 {len(self._found)} 個模型。"
        return ModelPick(self._panel, self._provider, self._found, note, keyword)


class SearchModal(_StaffOnly, ui.Modal, title="篩選模型"):
    keyword: ui.TextInput["SearchModal"] = ui.TextInput(label="模型 ID 包含", max_length=100)

    def __init__(self, pick: ModelPick) -> None:
        super().__init__()
        self._pick = pick
        self._panel = pick._panel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=self._pick.filtered(self.keyword.value))


class KeysModal(_StaffOnly, ui.Modal, title="貼上金鑰"):
    """🔑 貼上供應商的金鑰：用 `MASTER_KEY` 加密存 DB，和 `.env` 的一起輪替（05 §2）。

    金鑰只出現在這個 Modal；之後介面只顯示末四碼，日誌和稽核不記金鑰。
    """

    def __init__(self, panel: AdminPanel, provider: ProviderRecord) -> None:
        super().__init__()
        self._panel, self._provider = panel, provider
        # 不預先填入舊的金鑰：Modal 的內容會送回 Discord
        self.keys: ui.TextInput[KeysModal] = ui.TextInput(
            label="金鑰（多把用逗號或換行分隔；留空 = 清掉）",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=4000,
        )
        self.add_item(self.keys)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        keys = split_keys(self.keys.value)
        if await self._panel.catalog.set_keys(
            self._provider.id, keys, actor_id=interaction.user.id
        ):
            _audit(interaction, "provider_keys_set", provider=self._provider.name, count=len(keys))
        name = self._provider.name
        text = (
            f"✅ **{name}**：已存 {len(keys)} 把（{masked(keys)}），不用重啟就能用。"
            if keys
            else f"✅ **{name}**：已清掉 /admin 貼上的金鑰（`.env` 的不受影響）。"
        )
        done = ui.LayoutView()
        done.add_item(ui.TextDisplay(text))
        await interaction.response.edit_message(view=done)
        await self._panel.refresh()


class ModelModal(_StaffOnly, ui.Modal, title="新增模型"):
    def __init__(
        self, panel: AdminPanel, provider: ProviderRecord, found: Discovered | None
    ) -> None:
        super().__init__()
        self._panel, self._provider = panel, provider
        price = ""
        if found is not None and found.price_in is not None and found.price_out is not None:
            price = f"{found.price_in:g} / {found.price_out:g}"
        self.model_id: ui.TextInput[ModelModal] = ui.TextInput(
            label="模型 ID", default=found.model_id if found else None, max_length=200
        )
        self.display_name: ui.TextInput[ModelModal] = ui.TextInput(
            label="顯示名稱",
            default=(found.name or found.model_id)[:100] if found else None,
            max_length=100,
        )
        guard = found is not None and "guard" in found.model_id.lower()
        self.kind: ui.Select[ModelModal] = ui.Select(
            custom_id="admin:model_kind",
            options=[
                discord.SelectOption(
                    label="chat（回答問題，也能當審查員）", value="chat", default=not guard
                ),
                discord.SelectOption(
                    label="moderation（只能審查）", value="moderation", default=guard
                ),
                discord.SelectOption(label="image（生圖）", value="image"),
            ],
        )
        self.vision: ui.Select[ModelModal] = ui.Select(
            custom_id="admin:model_vision",
            options=[
                discord.SelectOption(label="不能，或不確定", value="no", default=True),
                discord.SelectOption(label="能看圖", value="yes"),
            ],
        )
        self.prices: ui.TextInput[ModelModal] = ui.TextInput(
            label=PRICE_LABEL,
            placeholder=PRICE_HINT,
            default=price or None,
            required=False,
        )
        self.add_item(self.model_id)
        self.add_item(self.display_name)
        self.add_item(ui.Label(text="種類", component=self.kind))
        self.add_item(ui.Label(text="能不能看圖（只對 chat 有用）", component=self.vision))
        self.add_item(self.prices)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        kind = (self.kind.values or ["chat"])[0]
        try:
            price_in, price_out, cache_hit = parse_prices(self.prices.value)
        except ValueError as exc:
            await interaction.response.send_message(f"價格格式不對：{exc}", ephemeral=True)
            return
        model = NewModel(
            self.model_id.value.strip(),
            self.display_name.value.strip(),
            kind,
            price_in,
            price_out,
            cache_hit,
            vision=kind == "chat" and self.vision.values == ["yes"],
        )
        try:
            await self._panel.catalog.add_model(
                self._provider.id, model, actor_id=interaction.user.id
            )
        except IntegrityError:
            await interaction.response.send_message(
                "這個供應商底下已經有這個模型。", ephemeral=True
            )
            return
        _audit(interaction, "model_added", provider=self._provider.name, model=model.model_id)
        # Components V2 的訊息不能改回純文字，用一個只有文字的 view
        done = ui.LayoutView()
        done.add_item(ui.TextDisplay(f"✅ 已新增 **{model.display_name}**，不用重啟就能使用。"))
        await interaction.response.edit_message(view=done)
        await self._panel.refresh()


def make_admin_command(
    catalog: Catalog, discover: Discover, home: Home
) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(name="admin", description="開發者面板：狀態、緊急停止、使用者、模型")
    @app_commands.guild_only()
    async def admin(interaction: discord.Interaction) -> None:
        role = await role_of(interaction, home.access)
        if not staff(role):
            await interaction.response.send_message(DENIED, ephemeral=True)
            return
        panel = AdminPanel(catalog, discover, role, home, await home.status())
        panel.origin = interaction
        await interaction.response.send_message(view=panel, ephemeral=True)

    return admin
