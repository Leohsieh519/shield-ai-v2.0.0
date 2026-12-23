"""`/admin` 的「🎉 試用活動」：建立、修改與停用活動（05 §4、#318）。

- 從「💳 方案與額度」頁的按鈕打開，是另一則 ephemeral 訊息；結果顯示在畫面上方。
- 一個 Modal 最多 5 個欄位，所以先編輯**草稿**（基本、對象、優惠三個 Modal），看過摘要再儲存；
  按儲存之前不寫入。新增和修改共用同一頁。
- 每個按鈕、選單、Modal 都重新檢查是不是 Developer；規則在 `control/billing.py`。
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import discord
import structlog
from discord import ui

from shield_ai.adapters.discord.billing_admin import (
    MAX_DAYS,
    MAX_NUMBER,
    MAX_OPTIONS,
    Check,
    Checked,
    parse_number,
    parse_time,
    picked,
    when,
)
from shield_ai.adapters.discord.system_admin import parse_id
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.panel import TIMEOUT_S
from shield_ai.control.billing import MAX_BANNER, Billing, BillingMode
from shield_ai.storage.campaigns import CampaignInfo
from shield_ai.storage.tiers import TierInfo

log = structlog.get_logger(__name__)

SCOPES = {"all": "所有人", "new_users": "新使用者", "guild": "一個伺服器", "role": "一個角色"}
BENEFITS = {
    "tier": "暫時升級",
    "points_bonus": "每個週期多給點數",
    "multiplier_discount": "扣點打折",
    "reset_card": "送重置卡",
}
NO_TIER = "-"
LIST_LIMIT = 8
NAME_CHARS = 32
Callback = Callable[[discord.Interaction], Awaitable[None]]


def scope_text(info: CampaignInfo) -> str:
    if info.scope == "new_users":
        return f"第一次使用在 {info.new_user_days} 天內的人"
    if info.scope == "guild":
        return f"在伺服器 `{info.scope_id}` 使用的人"
    if info.scope == "role":
        return f"有角色 <@&{info.scope_id}> `{info.scope_id}` 的人"
    return SCOPES["all"]


def offer_text(info: CampaignInfo, tiers: Sequence[TierInfo]) -> str:
    if info.benefit == "tier":
        names = {t.id: t.name for t in tiers}
        return f"暫時升級成「{names.get(info.tier_id or '', '已刪除的等級')}」"
    if info.benefit == "points_bonus":
        return f"每個週期多 {info.amount} 點"
    if info.benefit == "multiplier_discount":
        return f"每次少扣 {info.amount}%"
    if info.benefit == "reset_card":
        days = "不會過期" if info.card_days is None else f"領取後 {info.card_days} 天內有效"
        return f"送 {info.amount} 張重置卡（{days}）"
    return "⚠️ 還沒設定"


def state_text(info: CampaignInfo, now: datetime) -> str:
    if info.ends_at <= now:
        return "⚪ 已結束"
    if not info.enabled:
        return "⏸️ 停用"
    if info.starts_at > now:
        return "🕒 還沒開始"
    if info.max_users and info.claimed >= info.max_users:
        return "🈵 名額已滿"
    return "🟢 進行中"


def _places(info: CampaignInfo) -> str:
    return f"{info.claimed} / {info.max_users or '不限'}"


def list_text(
    campaigns: Sequence[CampaignInfo],
    tiers: Sequence[TierInfo],
    mode: BillingMode,
    now: datetime,
    note: str = "",
) -> str:
    lines = ["### 🎉 試用活動", *([note] if note else [])]
    if mode is BillingMode.TRIAL:
        lines.append("⚠️ 現在是試用期，切換到正式計費之後才會開始領取。")
    for c in campaigns[:LIST_LIMIT]:
        lines.append(f"- **{c.name}** `{c.id}` {state_text(c, now)} ・ 領取 {_places(c)}")
        lines.append(f"  -# {offer_text(c, tiers)} ・ {scope_text(c)} ・ 到 {when(c.ends_at)}")
    if not campaigns:
        lines.append("- 還沒有活動")
    if len(campaigns) > LIST_LIMIT:
        lines.append("-# 比較舊的活動可以從選單選")
    lines.append(
        "-# 符合資格的人提問、打開 `/模型` 或 `/說明` 時自動領取，每人一次。"
        "停用只停止新的領取。每個變更都寫進稽核日誌。"
    )
    return "\n".join(lines)


def draft_text(info: CampaignInfo, tiers: Sequence[TierInfo], note: str = "") -> str:
    title = "新增活動" if info.id is None else f"修改活動 `{info.id}`"
    lines = [
        f"### 🎉 {title}（還沒儲存）",
        *([note] if note else []),
        f"**名稱**：{info.name}",
        f"**時間**：{when(info.starts_at)} 到 {when(info.ends_at)}（台灣時間）",
        f"**對象**：{scope_text(info)}",
        f"**優惠**：{offer_text(info, tiers)}",
        f"**名額**：{info.max_users or '不限'}",
        f"**公告**：{info.banner_text or '沒有'}",
    ]
    if info.claimed:
        lines.append(
            f"-# 已經有 {info.claimed} 人領取：優惠不能再改，"
            "修改結束時間也不影響已經領的人；要換優惠請停用後另外開一個。"
        )
    return "\n".join(lines)


def _button(
    action: str,
    label: str,
    callback: Callback,
    style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    *,
    disabled: bool = False,
) -> ui.Button["CampaignView"]:
    button = ui.Button[CampaignView](
        label=label, style=style, custom_id=f"admin:campaign:{action}", disabled=disabled
    )
    button.callback = callback  # type: ignore[method-assign, assignment]
    return button


class CampaignView(Checked, ui.LayoutView):
    def __init__(
        self,
        billing: Billing,
        check: Check,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self.billing, self._check, self.clock = billing, check, clock
        self.mode = BillingMode.TRIAL
        self.tiers: list[TierInfo] = []
        self.campaigns: list[CampaignInfo] = []
        self.picked: int | None = None
        self.draft: CampaignInfo | None = None
        """正在編輯、還沒儲存的活動；None 時顯示清單。"""
        self.note = ""

    async def load(self) -> "CampaignView":
        self.mode = (await self.billing.status()).mode
        self.tiers = await self.billing.tiers()
        self.campaigns = await self.billing.campaigns(MAX_OPTIONS)
        return self.render()

    def current(self) -> CampaignInfo | None:
        return next((c for c in self.campaigns if c.id == self.picked), None)

    def render(self) -> "CampaignView":
        self.clear_items()
        items = self._list() if self.draft is None else self._editor(self.draft)
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))
        return self

    def _list(self) -> list[ui.Item["CampaignView"]]:
        now, current = self.clock(), self.current()
        items: list[ui.Item[CampaignView]] = [
            ui.TextDisplay(list_text(self.campaigns, self.tiers, self.mode, now, self.note))
        ]
        if self.campaigns:
            select = ui.Select[CampaignView](
                placeholder="選活動來修改或停用…",
                custom_id="admin:campaign:pick",
                options=[
                    discord.SelectOption(
                        label=c.name,
                        value=str(c.id),
                        description=f"{state_text(c, now)} ・ {offer_text(c, self.tiers)}"[:100],
                        default=c.id == self.picked,
                    )
                    for c in self.campaigns
                ],
            )
            select.callback = self._pick  # type: ignore[method-assign]
            items.append(ui.ActionRow(select))
        stop = current is None or current.enabled
        items.append(
            ui.ActionRow(
                _button("add", "➕ 新增活動…", self._add, discord.ButtonStyle.primary),
                _button("edit", "✏️ 修改", self._edit, disabled=current is None),
                _button(
                    "toggle",
                    "⏸️ 停用" if stop else "▶️ 啟用",
                    self._toggle,
                    disabled=current is None,
                ),
            )
        )
        return items

    def _editor(self, draft: CampaignInfo) -> list[ui.Item["CampaignView"]]:
        style = discord.ButtonStyle
        save = "建立活動" if draft.id is None else "儲存修改"
        return [
            ui.TextDisplay(draft_text(draft, self.tiers, self.note)),
            ui.ActionRow(
                _button("basic", "📝 基本…", self._basic),
                _button("scope", "👥 對象…", self._scope),
                _button("offer", "🎁 優惠…", self._offer, disabled=draft.claimed > 0),
            ),
            ui.ActionRow(
                _button("save", save, self._save, style.success, disabled=not draft.benefit),
                _button("cancel", "取消", self._cancel),
            ),
        ]

    async def show(self, interaction: discord.Interaction, note: str = "") -> None:
        """重新讀資料並更新畫面。"""
        self.note = note
        await self.load()
        await interaction.response.edit_message(view=self)

    async def _pick(self, interaction: discord.Interaction) -> None:
        self.picked = int(picked(interaction))
        await self.show(interaction)

    async def _add(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(BasicModal(self, None))

    async def _edit(self, interaction: discord.Interaction) -> None:
        self.campaigns = await self.billing.campaigns(MAX_OPTIONS)
        self.draft = self.current()
        await self.show(interaction)

    async def _toggle(self, interaction: discord.Interaction) -> None:
        current = self.current()
        assert current is not None and current.id is not None
        enabled = not current.enabled
        await self.billing.enable_campaign(current.id, enabled, actor_id=interaction.user.id)
        log.info("admin_change", user_id=interaction.user.id, action="campaign_enable")
        await self.show(interaction, f"✅ 已{'啟用' if enabled else '停用'}「{current.name}」。")

    async def _basic(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(BasicModal(self, self.draft))

    async def _scope(self, interaction: discord.Interaction) -> None:
        assert self.draft is not None
        await interaction.response.send_modal(ScopeModal(self, self.draft))

    async def _offer(self, interaction: discord.Interaction) -> None:
        assert self.draft is not None
        await interaction.response.send_modal(OfferModal(self, self.draft))

    async def _save(self, interaction: discord.Interaction) -> None:
        if (draft := self.draft) is None:  # 連按兩次
            await self.show(interaction, self.note)
            return
        self.draft = None
        try:
            self.picked = await self.billing.save_campaign(draft, actor_id=interaction.user.id)
        except ValueError as exc:
            self.draft = draft
            await self.show(interaction, f"⛔ {exc}")
            return
        log.info("admin_change", user_id=interaction.user.id, action="campaign_save")
        await self.show(interaction, f"✅ 已儲存「{draft.name}」。")

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.draft = None
        await self.show(interaction, "已取消，沒有變更。")


class _DraftModal(Checked, ui.Modal):
    """改草稿的一部分；格式不對時把原因顯示在畫面上，草稿不變。"""

    def __init__(self, view: CampaignView, title: str) -> None:
        super().__init__(title=title)
        self._view, self._check = view, view._check

    def edited(self, interaction: discord.Interaction) -> CampaignInfo:
        raise NotImplementedError

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            self._view.draft = self.edited(interaction)
        except ValueError as exc:
            await self._view.show(interaction, f"⛔ {exc}")
            return
        await self._view.show(interaction)


class BasicModal(_DraftModal):
    def __init__(self, view: CampaignView, draft: CampaignInfo | None) -> None:
        super().__init__(view, "新增活動" if draft is None else "活動的基本設定")
        self._draft = draft
        self.name: ui.TextInput[Any] = ui.TextInput(
            label="名稱（使用者看得到）",
            max_length=NAME_CHARS,
            default=draft.name if draft else None,
        )
        self.starts: ui.TextInput[Any] = ui.TextInput(
            label="開始（台灣時間，留空 = 現在）",
            placeholder="2027-01-01 00:00",
            required=False,
            max_length=20,
            default=when(draft.starts_at) if draft else None,
        )
        self.ends: ui.TextInput[Any] = ui.TextInput(
            label="結束（台灣時間）",
            placeholder="2027-01-31 00:00",
            max_length=20,
            default=when(draft.ends_at) if draft else None,
        )
        self.places: ui.TextInput[Any] = ui.TextInput(
            label="名額（0 = 不限）", max_length=9, default=str(draft.max_users if draft else 0)
        )
        self.banner: ui.TextInput[Any] = ui.TextInput(
            label="公告（顯示在回答下面，可以不填）",
            placeholder="🎉 限時試用中，至 1/31",
            required=False,
            max_length=MAX_BANNER,
            default=draft.banner_text if draft else None,
        )
        for item in (self.name, self.starts, self.ends, self.places, self.banner):
            self.add_item(item)

    def edited(self, interaction: discord.Interaction) -> CampaignInfo:
        ends = parse_time(self.ends.value)
        if ends is None:
            raise ValueError("請填結束時間")
        starts = parse_time(self.starts.value) or self._view.clock()
        base = self._draft or CampaignInfo("", starts, ends)
        return replace(
            base,
            name=" ".join(self.name.value.split()),
            starts_at=starts,
            ends_at=ends,
            max_users=parse_number(self.places.value, "名額", MAX_NUMBER),
            banner_text=self.banner.value.strip() or None,
        )


class ScopeModal(_DraftModal):
    def __init__(self, view: CampaignView, draft: CampaignInfo) -> None:
        super().__init__(view, "活動的對象")
        self._draft = draft
        self.scope = ui.Select[Any](
            custom_id="admin:campaign:scope_choice",
            options=[
                discord.SelectOption(label=v, value=k, default=k == draft.scope)
                for k, v in SCOPES.items()
            ],
        )
        self.target: ui.TextInput[Any] = ui.TextInput(
            label="伺服器或角色的 ID（選這兩種才要填）",
            required=False,
            max_length=40,
            default=str(draft.scope_id) if draft.scope_id else None,
        )
        self.days: ui.TextInput[Any] = ui.TextInput(
            label="新使用者：第一次使用在幾天內",
            required=False,
            max_length=4,
            default=str(draft.new_user_days) if draft.new_user_days else None,
        )
        self.add_item(ui.Label(text="誰可以領", component=self.scope))
        self.add_item(self.target)
        self.add_item(self.days)

    def edited(self, interaction: discord.Interaction) -> CampaignInfo:
        scope, target, days = self.scope.values[0], None, None
        if scope == "new_users":
            days = parse_number(self.days.value, "第一次使用在幾天內", MAX_DAYS, 1)
        elif scope != "all":
            target = parse_id(self.target.value)
            if target is None:
                raise ValueError("請填伺服器或角色的 ID（數字）")
            guild = interaction.guild
            if scope == "role" and (guild is None or guild.get_role(target) is None):
                raise ValueError("這個伺服器沒有這個角色；角色的活動要在那個伺服器裡設定")
        return replace(self._draft, scope=scope, scope_id=target, new_user_days=days)


class OfferModal(_DraftModal):
    def __init__(self, view: CampaignView, draft: CampaignInfo) -> None:
        super().__init__(view, "活動的優惠")
        self._draft = draft
        self.benefit = ui.Select[Any](
            custom_id="admin:campaign:benefit",
            options=[
                discord.SelectOption(label=v, value=k, default=k == draft.benefit)
                for k, v in BENEFITS.items()
            ],
        )
        self.tier = ui.Select[Any](
            custom_id="admin:campaign:tier",
            options=[
                discord.SelectOption(label="不適用", value=NO_TIER, default=draft.tier_id is None),
                *(
                    discord.SelectOption(label=t.name, value=t.id, default=t.id == draft.tier_id)
                    for t in view.tiers[: MAX_OPTIONS - 1]
                ),
            ],
        )
        self.amount: ui.TextInput[Any] = ui.TextInput(
            label="數量：每週期多幾點 / 少扣幾 % / 幾張卡",
            required=False,
            max_length=9,
            default=str(draft.amount) if draft.amount else None,
        )
        self.card_days: ui.TextInput[Any] = ui.TextInput(
            label="重置卡領取後幾天內有效（留空 = 不會過期）",
            required=False,
            max_length=4,
            default=str(draft.card_days) if draft.card_days else None,
        )
        self.add_item(ui.Label(text="優惠", component=self.benefit))
        self.add_item(ui.Label(text="暫時升級成哪個等級", component=self.tier))
        self.add_item(self.amount)
        self.add_item(self.card_days)

    def edited(self, interaction: discord.Interaction) -> CampaignInfo:
        benefit, tier = self.benefit.values[0], self.tier.values[0]
        amount = card_days = None
        if benefit == "tier":
            if tier == NO_TIER:
                raise ValueError("請選要暫時升級成哪個等級")
        else:
            amount = parse_number(self.amount.value, "數量", MAX_NUMBER, 1)
            if benefit == "reset_card" and self.card_days.value.strip():
                card_days = parse_number(self.card_days.value, "幾天內有效", MAX_DAYS, 1)
        return replace(
            self._draft,
            benefit=benefit,
            tier_id=tier if benefit == "tier" else None,
            amount=amount,
            card_days=card_days,
        )
