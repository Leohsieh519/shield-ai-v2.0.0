"""`/admin` 的「💳 計費」與「💳 等級與重置」，以及模型的倍率與最低等級（05 §4、#318、#464）。

- `BillingView`（「💳 方案與額度」頁）：計費模式、等級、全部的授予、授予角色、重置所有人。
- `TargetBilling`（「👤 使用者與伺服器」頁選好對象之後）：這個使用者或伺服器的授予；
  使用者另外可以重置與送重置卡。
- 兩個都是另一則 ephemeral 訊息；結果顯示在畫面上方。
- 每個按鈕、選單、Modal 都重新檢查是不是 Developer（`check` 是 `/admin` 面板的檢查）。
- 規則（預設等級不能刪、沒有等級不能切到正式計費…）在 `control/billing.py` 與
  `storage/tiers.py`，寫入和稽核在同一個交易；這裡只驗證輸入格式。
- **立即切換**模式與**重置所有人**會影響所有人，要再確認一次；排程可以取消，不用確認。
"""

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Self

import discord
import structlog
from discord import ui

from shield_ai.adapters.discord.system_admin import parse_id
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.panel import TIMEOUT_S
from shield_ai.control.billing import (
    MAX_CARDS,
    MAX_WINDOW_HOURS,
    Allowance,
    Billing,
    BillingMode,
    BillingStatus,
    TargetType,
    limits_text,
)
from shield_ai.control.quotas import TAIPEI
from shield_ai.providers.catalog import Catalog
from shield_ai.storage.catalog import ModelRecord
from shield_ai.storage.resets import Card
from shield_ai.storage.tiers import Grant, TierInfo

log = structlog.get_logger(__name__)

Check = Callable[[discord.Interaction], Awaitable[bool]]
"""能不能操作；不能時自己回覆拒絕訊息。"""

MODES = {BillingMode.TRIAL: "試用期", BillingMode.PAID: "正式計費"}
TARGETS: dict[TargetType, str] = {"user": "使用者", "role": "角色", "guild": "伺服器"}
PERIOD_CHOICES = {"day": "每天", "week": "每週（週一）", "month": "每月（1 日）"}
TIER_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_NUMBER = 1_000_000
"""點數與高低順序的上限。"""
MAX_DAYS = 3650
MAX_MULTIPLIER = 100
MAX_OPTIONS = 25
LIST_LIMIT = 10
"""授予最多列幾筆；選單可以選到最新的 25 筆。"""
REASON_CHARS = 200
TIME_FORMAT = "%Y-%m-%d %H:%M"
ANY_TIER = "-"
"""最低等級選單的「不限」；等級代號不會是這個（`TIER_ID`）。"""


def parse_number(text: str, label: str, maximum: int = MAX_NUMBER, minimum: int = 0) -> int:
    text = text.strip()
    if not re.fullmatch(r"[0-9]{1,9}", text) or not minimum <= int(text) <= maximum:
        raise ValueError(f"「{label}」要填 {minimum} 到 {maximum} 的整數")
    return int(text)


def parse_time(text: str) -> datetime | None:
    """台灣時間；空白 = `None`（立即）。"""
    if not text.strip():
        return None
    try:
        return datetime.strptime(text.strip(), TIME_FORMAT).replace(tzinfo=TAIPEI)
    except ValueError:
        raise ValueError("時間的格式要像 2027-01-01 00:00（台灣時間）") from None


def parse_multiplier(text: str) -> float:
    text = text.strip().removeprefix("×")
    if not re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,2})?", text) or float(text) > MAX_MULTIPLIER:
        raise ValueError(f"「倍率」要填 0 到 {MAX_MULTIPLIER} 的數字（最多 2 位小數，0 = 不扣點）")
    return float(text)


def when(at: datetime) -> str:
    return at.astimezone(TAIPEI).strftime(TIME_FORMAT)


def _target(grant: Grant) -> str:
    mention = {"user": f"<@{grant.target_id}> ", "role": f"<@&{grant.target_id}> "}
    label = TARGETS[grant.target_type]  # type: ignore[index]
    return f"{label} {mention.get(grant.target_type, '')}`{grant.target_id}`"


def _until(grant: Grant) -> str:
    return "永久" if grant.expires_at is None else f"{when(grant.expires_at)} 到期"


def billing_text(
    status: BillingStatus, tiers: Sequence[TierInfo], grants: Sequence[Grant], note: str = ""
) -> str:
    names = {t.id: t.name for t in tiers}
    lines = ["### 💳 計費", *([note] if note else []), f"**模式**：{MODES[status.mode]}"]
    if status.next is not None:
        lines.append(f"⏰ {when(status.next.at)} 切換成{MODES[status.next.mode]}")
    lines.append(f"**等級**（{len(tiers)}，由低到高）")
    lines += [
        f"- {t.name} `{t.id}`：{limits_text(t)} ・ 順序 {t.rank}"
        f"{' ・ 預設' if t.is_default else ''}"
        for t in tiers
    ] or ["- 沒有；要先建立等級，才能切換到正式計費"]
    lines.append(f"**授予**（{len(grants)}）")
    lines += [
        f"- {_target(g)} → {names.get(g.tier_id, g.tier_id)}，{_until(g)}"
        for g in grants[:LIST_LIMIT]
    ] or ["- 沒有；大家都是預設等級"]
    if len(grants) > LIST_LIMIT:
        lines.append(f"-# 還有 {len(grants) - LIST_LIMIT} 筆沒有列出")
    lines.append(
        "-# 每回合扣的點數 = 模型的倍率，在 🤖 模型 →「🧩 能力」設定。"
        "同時有多個授予時用順序最高的；角色授予只在那個伺服器有效。每個變更都寫進稽核日誌。"
    )
    return "\n".join(lines)


def target_billing_text(
    kind: Literal["user", "guild"],
    target_id: int,
    tiers: Sequence[TierInfo],
    grants: Sequence[Grant],
    cards: Sequence[Card],
    allowance: Allowance | None = None,
    note: str = "",
) -> str:
    names = {t.id: t.name for t in tiers}
    mention = f"<@{target_id}> " if kind == "user" else ""
    lines = [f"### 💳 {TARGETS[kind]} {mention}`{target_id}`", *([note] if note else [])]
    lines.append(f"**授予的等級**（{len(grants)}）")
    lines += [f"- {names.get(g.tier_id, g.tier_id)}，{_until(g)}" for g in grants[:LIST_LIMIT]]
    if not grants:
        default = next((t.name for t in tiers if t.is_default), None)
        lines.append("- 沒有" + (f"；預設是「{default}」" if default else "；還沒有建立等級"))
    if kind == "user":
        first = cards[0].expires_at if cards else None
        until = "" if first is None else f"，最近一張 {when(first)} 到期"
        lines.append(f"**重置卡**：{len(cards)} 張{until}")
        if allowance is not None:
            lines.append(f"**點數**（{allowance.tier.name}；不含角色與伺服器的授予）")
            lines += [f"- {x}" for x in allowance.left_lines() or ["點數不限"]]
    lines.append(
        "-# 只列直接給這個對象的授予；同時有角色或伺服器的授予時用順序最高的。"
        "每個變更都寫進稽核日誌。"
    )
    return "\n".join(lines)


class Checked:
    _check: Check

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self._check(interaction)


class _BillingBase(Checked, ui.LayoutView):
    """兩個計費畫面共用的：讀寫、按鈕，以及授予的選單。"""

    def __init__(
        self,
        billing: Billing,
        check: Check,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self.billing, self._check, self.clock = billing, check, clock
        self.tiers: list[TierInfo] = []
        self.grants: list[Grant] = []
        self.grant_id: int | None = None
        """選單選到的授予。"""
        self.note = ""

    async def load(self) -> Self:
        raise NotImplementedError

    def _button(
        self,
        action: str,
        label: str,
        style: discord.ButtonStyle,
        callback: Callable[[discord.Interaction], Awaitable[None]],
        disabled: bool = False,
    ) -> ui.Button[Any]:
        button = ui.Button[Any](
            label=label, style=style, custom_id=f"admin:billing:{action}", disabled=disabled
        )
        button.callback = callback  # type: ignore[method-assign, assignment]
        return button

    def _select(
        self,
        action: str,
        placeholder: str,
        options: list[discord.SelectOption],
        callback: Callable[[discord.Interaction], Awaitable[None]],
    ) -> ui.ActionRow[Any]:
        select = ui.Select[Any](
            placeholder=placeholder, options=options, custom_id=f"admin:billing:{action}"
        )
        select.callback = callback  # type: ignore[method-assign, assignment]
        return ui.ActionRow(select)

    async def show(self, interaction: discord.Interaction, note: str = "") -> None:
        """重新讀資料並更新畫面。"""
        self.note = note
        await self.load()
        await interaction.response.edit_message(view=self)

    async def write(
        self, interaction: discord.Interaction, action: str, write: Awaitable[Any], done: str
    ) -> None:
        """執行一個寫入；不符合規則時（`ValueError`）把原因顯示在畫面上。"""
        try:
            await write
        except ValueError as exc:
            await self.show(interaction, f"⛔ {exc}")
            return
        log.info("admin_change", user_id=interaction.user.id, action=action)
        await self.show(interaction, f"✅ {done}")

    # ── 授予 ──

    def grant_items(self, add: str) -> list[ui.Item[Any]]:
        """選授予來移除，以及新增的按鈕。"""
        items: list[ui.Item[Any]] = []
        if self.grants:
            names = {t.id: t.name for t in self.tiers}
            items.append(
                self._select(
                    "grant",
                    "選授予來移除…",
                    [
                        discord.SelectOption(
                            label=f"{TARGETS[g.target_type]} {g.target_id}",  # type: ignore[index]
                            value=str(g.id),
                            description=f"{names.get(g.tier_id, g.tier_id)}，{_until(g)}"[:100],
                            default=g.id == self.grant_id,
                        )
                        for g in self.grants[:MAX_OPTIONS]
                    ],
                    self._pick_grant,
                )
            )
        style = discord.ButtonStyle
        no_grant = all(g.id != self.grant_id for g in self.grants)
        items.append(
            ui.ActionRow(
                self._button("grant_add", add, style.secondary, self._grant, not self.tiers),
                self._button("grant_del", "🗑️ 移除授予", style.danger, self._revoke, no_grant),
            )
        )
        return items

    async def _grant(self, interaction: discord.Interaction) -> None:
        raise NotImplementedError

    async def _pick_grant(self, interaction: discord.Interaction) -> None:
        self.grant_id = int(picked(interaction))
        await self.show(interaction)

    async def _revoke(self, interaction: discord.Interaction) -> None:
        assert self.grant_id is not None
        await self.write(
            interaction,
            "tier_revoke",
            self.billing.revoke(self.grant_id, actor_id=interaction.user.id),
            "已移除授予。",
        )

    async def reset_usage(
        self, interaction: discord.Interaction, user_id: int | None, reason: str | None
    ) -> None:
        await self.write(
            interaction,
            "usage_reset",
            self.billing.reset(user_id, actor_id=interaction.user.id, reason=reason),
            f"已重置{'所有人' if user_id is None else f'使用者 `{user_id}` '}的用量。",
        )


class BillingView(_BillingBase):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.status = BillingStatus(BillingMode.TRIAL)
        self.tier_id: str | None = None
        """選單選到的等級。"""
        self.pending: tuple[BillingMode | None, str | None] | None = None
        """等待確認的立即切換：（模式, 原因）；模式是 None 時是重置所有人。"""

    async def load(self) -> Self:
        self.status = await self.billing.status()
        self.tiers = await self.billing.tiers()
        self.grants = await self.billing.grants()
        return self.render()

    def tier(self) -> TierInfo | None:
        return next((t for t in self.tiers if t.id == self.tier_id), None)

    def render(self) -> Self:
        self.clear_items()
        if self.pending is not None:
            mode = self.pending[0]
            self.add_item(self._reset_box() if mode is None else self._confirm_box(mode))
            return self
        style = discord.ButtonStyle
        items: list[ui.Item[BillingView]] = [
            ui.TextDisplay(billing_text(self.status, self.tiers, self.grants, self.note))
        ]
        row = [self._button("mode", "🔁 切換模式…", style.primary, self._mode)]
        if self.status.next is not None:
            row.append(self._button("unschedule", "取消排程", style.secondary, self._unschedule))
        items.append(ui.ActionRow(*row))
        if self.tiers:
            items.append(
                self._select(
                    "tier",
                    "選等級來修改或刪除…",
                    [
                        discord.SelectOption(
                            label=t.name, value=t.id, description=limits_text(t), default=t == tier
                        )
                        for tier in [self.tier()]
                        for t in self.tiers[:MAX_OPTIONS]
                    ],
                    self._pick_tier,
                )
            )
        no_tier = self.tier() is None
        items.append(
            ui.ActionRow(
                self._button("tier_add", "➕ 新增等級", style.secondary, self._add_tier),
                self._button("tier_edit", "✏️ 修改", style.secondary, self._edit_tier, no_tier),
                self._button("limits", "⏱️ 週期與上限…", style.secondary, self._limits, no_tier),
                self._button("tier_del", "🗑️ 刪除", style.danger, self._delete_tier, no_tier),
            )
        )
        items += self.grant_items("🎁 授予角色…")
        items.append(
            ui.ActionRow(
                self._button(
                    "reset",
                    "♻️ 重置所有人…",
                    style.secondary,
                    self._reset,
                    self.status.mode is BillingMode.TRIAL,  # 試用期不扣點數，沒有東西可以重置
                )
            )
        )
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))
        return self

    def _confirm_box(self, mode: BillingMode) -> ui.Container["BillingView"]:
        text = f"### 🔁 確定要立即切換成{MODES[mode]}嗎？\n"
        if mode is BillingMode.PAID:
            default = next((t for t in self.tiers if t.is_default), None)
            text += "所有人從下一次提問開始扣點，並照等級限制能用的模型。"
            if default is not None:
                text += f"沒有授予的人是「{default.name}」（{limits_text(default)}）。"
        else:
            text += "所有人從下一次提問開始不再扣點，也不限制等級。"
        if self.status.next is not None:
            text += "\n原本的排程會一起取消。"
        text += "\n-# 進行中的任務照原本的規則跑完。預算、速率限制等上限不受影響。"
        return self._ask(text, "確定切換")

    def _reset_box(self) -> ui.Container["BillingView"]:
        return self._ask(
            "### ♻️ 確定要重置所有人的用量嗎？\n"
            "每個人的點數都會重新計算，不能復原。\n"
            "-# 預算、速率限制與工具次數不受影響。",
            "確定重置所有人",
        )

    def _ask(self, text: str, yes: str) -> ui.Container["BillingView"]:
        style = discord.ButtonStyle
        return ui.Container(
            ui.TextDisplay(text),
            ui.ActionRow(
                self._button("confirm", yes, style.danger, self._confirm),
                self._button("cancel", "取消", style.secondary, self._cancel),
            ),
            accent_color=theme.RED,
        )

    # ── 模式 ──

    async def _mode(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ModeModal(self))

    async def choose_mode(
        self,
        interaction: discord.Interaction,
        mode: BillingMode,
        at: datetime | None,
        reason: str | None,
    ) -> None:
        self.status = await self.billing.status()
        if mode is self.status.mode:
            await self.show(interaction, f"現在就是{MODES[mode]}，沒有變更。")
        elif at is None:
            self.pending = (mode, reason)
            await self.show(interaction)
        else:
            await self.write(
                interaction,
                "billing_schedule",
                self.billing.schedule(mode, at, actor_id=interaction.user.id, reason=reason),
                "已設定排程。",
            )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        if self.pending is None:  # 連按兩次
            await self.show(interaction, self.note)
            return
        (mode, reason), self.pending = self.pending, None
        if mode is None:
            await self.reset_usage(interaction, None, reason)
            return
        await self.write(
            interaction,
            "billing_switch",
            self.billing.switch(mode, actor_id=interaction.user.id, reason=reason),
            f"已切換成{MODES[mode]}。",
        )

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.pending = None
        await self.show(interaction, "已取消，沒有變更。")

    async def _unschedule(self, interaction: discord.Interaction) -> None:
        # 排程可能剛好在這時候生效：用現在的模式，才不會把它切回去
        mode = (await self.billing.status()).mode
        await self.write(
            interaction,
            "billing_unschedule",
            self.billing.switch(mode, actor_id=interaction.user.id, reason="取消排程"),
            "已取消排程。",
        )

    # ── 等級 ──

    async def _pick_tier(self, interaction: discord.Interaction) -> None:
        self.tier_id = picked(interaction)
        await self.show(interaction)

    async def _add_tier(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TierModal(self, None))

    async def _edit_tier(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TierModal(self, self.tier()))

    async def _limits(self, interaction: discord.Interaction) -> None:
        tier = self.tier()
        assert tier is not None  # 沒選等級時按鈕停用
        await interaction.response.send_modal(LimitModal(self, tier))

    async def _delete_tier(self, interaction: discord.Interaction) -> None:
        assert self.tier_id is not None
        await self.write(
            interaction,
            "tier_delete",
            self.billing.delete_tier(self.tier_id, actor_id=interaction.user.id),
            f"已刪除等級 `{self.tier_id}`。",
        )

    # ── 授予角色、重置所有人 ──

    async def _grant(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(GrantModal(self, "role", None))

    async def _reset(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ResetModal(self))

    async def ask_reset(self, interaction: discord.Interaction, reason: str | None) -> None:
        self.pending = (None, reason)
        await self.show(interaction)


class TargetBilling(_BillingBase):
    """一個使用者或伺服器的等級授予；使用者另外可以重置與送重置卡。"""

    def __init__(
        self, kind: Literal["user", "guild"], target_id: int, *args: Any, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self.kind, self.target_id = kind, target_id
        self.cards: Sequence[Card] = ()
        self.allowance: Allowance | None = None
        """這個使用者現在的點數；試用期、伺服器與還沒有等級時是 None。"""

    async def load(self) -> Self:
        self.tiers = await self.billing.tiers()
        mine = (self.kind, self.target_id)
        self.grants = [
            g for g in await self.billing.grants() if (g.target_type, g.target_id) == mine
        ]
        if self.kind == "user":
            self.cards = await self.billing.cards(self.target_id)
            # 沒有預設等級讀不到點數；只看不領活動
            if self.tiers:
                self.allowance = await self.billing.allowance(self.target_id, None, (), claim=False)
        return self.render()

    def render(self) -> Self:
        self.clear_items()
        style = discord.ButtonStyle
        items = [
            ui.TextDisplay[Any](
                target_billing_text(
                    self.kind,
                    self.target_id,
                    self.tiers,
                    self.grants,
                    self.cards,
                    self.allowance,
                    self.note,
                )
            ),
            *self.grant_items("🎁 授予等級…"),
        ]
        if self.kind == "user":
            items.append(
                ui.ActionRow(
                    self._button("reset", "♻️ 重置用量…", style.secondary, self._reset),
                    self._button("cards", "🎫 送重置卡…", style.secondary, self._cards),
                )
            )
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))
        return self

    async def _grant(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(GrantModal(self, self.kind, self.target_id))

    async def _reset(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ResetModal(self))

    async def _cards(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(CardModal(self))


def picked(interaction: discord.Interaction) -> str:
    data: dict[str, Any] = dict(interaction.data or {})
    return str(data["values"][0])


class ModeModal(Checked, ui.Modal, title="切換計費模式"):
    def __init__(self, view: BillingView) -> None:
        super().__init__()
        self._view, self._check = view, view._check
        self.mode = ui.Select[ModeModal](
            custom_id="admin:billing:mode_choice",
            options=[discord.SelectOption(label=v, value=k.value) for k, v in MODES.items()],
        )
        self.at: ui.TextInput[ModeModal] = ui.TextInput(
            label="什麼時候（台灣時間，留空 = 立即）",
            placeholder="2027-01-01 00:00",
            required=False,
            max_length=20,
        )
        self.reason: ui.TextInput[ModeModal] = ui.TextInput(
            label="原因（會寫進稽核日誌，可以不填）", required=False, max_length=REASON_CHARS
        )
        self.add_item(ui.Label(text="切換成", component=self.mode))
        self.add_item(self.at)
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            at = parse_time(self.at.value)
        except ValueError as exc:
            await self._view.show(interaction, f"⛔ {exc}")
            return
        await self._view.choose_mode(
            interaction,
            BillingMode(self.mode.values[0]),
            at,
            self.reason.value.strip() or None,
        )


class TierModal(Checked, ui.Modal):
    """新增或修改等級；代號建立後不能改（模型與授予用它對應）。"""

    def __init__(self, view: BillingView, tier: TierInfo | None) -> None:
        super().__init__(title="新增等級" if tier is None else f"修改等級 {tier.id}"[:45])
        self._view, self._check, self._tier = view, view._check, tier
        self.key: ui.TextInput[TierModal] = ui.TextInput(
            label="代號（小寫英數與 -，之後不能改）", placeholder="plus", max_length=32
        )
        self.name: ui.TextInput[TierModal] = ui.TextInput(
            label="名稱（使用者看得到）", max_length=32, default=tier.name if tier else None
        )
        self.points: ui.TextInput[TierModal] = ui.TextInput(
            label="每個週期的點數（0 = 不限）",
            max_length=9,
            default=str(tier.points) if tier else None,
        )
        self.rank: ui.TextInput[TierModal] = ui.TextInput(
            label="高低順序（數字越大等級越高）",
            max_length=9,
            default=str(tier.rank) if tier else None,
        )
        self.default = ui.Select[TierModal](
            custom_id="admin:billing:tier_default",
            options=[
                discord.SelectOption(label=label, value=value, default=chosen)
                for label, value, chosen in (
                    ("不是", "no", tier is None or not tier.is_default),
                    ("是：沒有授予的人都用這個等級", "yes", tier is not None and tier.is_default),
                )
            ],
        )
        if tier is None:
            self.add_item(self.key)
        self.add_item(self.name)
        self.add_item(self.points)
        self.add_item(self.rank)
        self.add_item(ui.Label(text="預設等級", component=self.default))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self._view
        try:
            old = self._tier or TierInfo("", "", 0, 0, False)
            tier = replace(  # 週期與短時間上限不在這個視窗裡，保留原本的
                old,
                id=await self._id(),
                name=" ".join(self.name.value.split()),
                rank=parse_number(self.rank.value, "高低順序"),
                points=parse_number(self.points.value, "點數"),
                is_default=self.default.values == ["yes"],
            )
            if not tier.name:
                raise ValueError("請填等級的名稱")
        except ValueError as exc:
            await view.show(interaction, f"⛔ {exc}")
            return
        view.tier_id = tier.id
        await view.write(
            interaction,
            "tier_save",
            view.billing.save_tier(tier, actor_id=interaction.user.id),
            f"已儲存等級「{tier.name}」。",
        )

    async def _id(self) -> str:
        if self._tier is not None:
            return self._tier.id
        key = self.key.value.strip()
        if not TIER_ID.fullmatch(key):
            raise ValueError("「代號」只能用小寫英文、數字與 -")
        if any(t.id == key for t in await self._view.billing.tiers()):
            raise ValueError(f"已經有代號是 `{key}` 的等級，要修改請從選單選")
        return key


class LimitModal(Checked, ui.Modal):
    """等級多久重新計算一次、每個週期幾點，以及短時間上限（#464）。"""

    def __init__(self, view: BillingView, tier: TierInfo) -> None:
        super().__init__(title=f"週期與上限：{tier.name}"[:45])
        self._view, self._check, self._tier = view, view._check, tier
        self.period = ui.Select[LimitModal](
            custom_id="admin:billing:period",
            options=[
                discord.SelectOption(label=label, value=key, default=key == tier.period)
                for key, label in PERIOD_CHOICES.items()
            ],
        )
        self.points: ui.TextInput[LimitModal] = ui.TextInput(
            label="每個週期的點數（0 = 不限）", default=str(tier.points), max_length=9
        )
        self.window_points: ui.TextInput[LimitModal] = ui.TextInput(
            label="短時間上限：最多幾點（0 = 沒有）", default=str(tier.window_points), max_length=9
        )
        self.window_hours: ui.TextInput[LimitModal] = ui.TextInput(
            label=f"短時間上限：每幾小時（1 到 {MAX_WINDOW_HOURS}，沒有就填 0）",
            default=str(tier.window_hours),
            max_length=3,
        )
        self.add_item(ui.Label(text="多久重新計算一次（台灣時間午夜）", component=self.period))
        for item in (self.points, self.window_points, self.window_hours):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self._view
        try:
            tier = replace(
                self._tier,
                period=self.period.values[0],
                points=parse_number(self.points.value, "每個週期的點數"),
                window_points=parse_number(self.window_points.value, "最多幾點"),
                window_hours=parse_number(self.window_hours.value, "每幾小時", MAX_WINDOW_HOURS),
            )
        except ValueError as exc:
            await view.show(interaction, f"⛔ {exc}")
            return
        await view.write(
            interaction,
            "tier_limits",
            view.billing.save_tier(tier, actor_id=interaction.user.id),
            f"「{tier.name}」改成{limits_text(tier)}。",
        )


class GrantModal(Checked, ui.Modal, title="授予等級"):
    def __init__(self, view: _BillingBase, kind: TargetType, target_id: int | None) -> None:
        """`target_id` 是 None 時要填 ID（授予角色）。"""
        super().__init__()
        self._view, self._check = view, view._check
        self._kind, self._target_id = kind, target_id
        self.target: ui.TextInput[GrantModal] = ui.TextInput(
            label=f"{TARGETS[kind]} ID（也可以貼上 <@&…>）", max_length=40
        )
        self.tier = ui.Select[GrantModal](
            custom_id="admin:billing:grant_tier",
            options=[
                discord.SelectOption(label=t.name, value=t.id, description=limits_text(t))
                for t in view.tiers[:MAX_OPTIONS]
            ],
        )
        self.days: ui.TextInput[GrantModal] = ui.TextInput(
            label="幾天後到期（留空 = 永久）", required=False, max_length=4
        )
        if target_id is None:
            self.add_item(self.target)
        self.add_item(ui.Label(text="等級", component=self.tier))
        self.add_item(self.days)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self._view
        kind, target = self._kind, self._target_id
        try:
            if target is None:
                target = parse_id(self.target.value)
            if target is None:
                raise ValueError("請填對象的 ID（數字）")
            guild = interaction.guild
            if kind == "role" and (guild is None or guild.get_role(target) is None):
                raise ValueError("這個伺服器沒有這個角色；角色授予要在那個伺服器裡操作")
            days = self.days.value.strip()
            expires_at = (
                view.clock() + timedelta(days=parse_number(days, "幾天後到期", MAX_DAYS, 1))
                if days
                else None
            )
        except ValueError as exc:
            await view.show(interaction, f"⛔ {exc}")
            return
        await view.write(
            interaction,
            "tier_grant",
            view.billing.grant(
                kind,
                target,
                self.tier.values[0],
                actor_id=interaction.user.id,
                guild_id=interaction.guild_id if kind == "role" else None,
                expires_at=expires_at,
            ),
            f"已授予{TARGETS[kind]} `{target}`。",
        )


def _reason() -> ui.TextInput[Any]:
    return ui.TextInput(
        label="原因（會寫進稽核日誌，可以不填）", required=False, max_length=REASON_CHARS
    )


class ResetModal(Checked, ui.Modal, title="重置用量"):
    """`TargetBilling` 重置那個人；`BillingView` 是所有人，會再確認一次。"""

    def __init__(self, view: BillingView | TargetBilling) -> None:
        super().__init__()
        self._view, self._check = view, view._check
        self.reason = _reason()
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        reason = self.reason.value.strip() or None
        if isinstance(self._view, BillingView):
            await self._view.ask_reset(interaction, reason)
        else:
            await self._view.reset_usage(interaction, self._view.target_id, reason)


class CardModal(Checked, ui.Modal, title="送重置卡"):
    def __init__(self, view: TargetBilling) -> None:
        super().__init__()
        self._view, self._check = view, view._check
        self.count: ui.TextInput[CardModal] = ui.TextInput(
            label=f"幾張（1 到 {MAX_CARDS}）", default="1", max_length=3
        )
        self.days: ui.TextInput[CardModal] = ui.TextInput(
            label="幾天內有效（留空 = 不會過期）", required=False, max_length=4
        )
        self.reason = _reason()
        for item in (self.count, self.days, self.reason):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self._view
        try:
            count = parse_number(self.count.value, "幾張", MAX_CARDS, 1)
            text = self.days.value.strip()
            days = parse_number(text, "幾天內有效", MAX_DAYS, 1) if text else None
        except ValueError as exc:
            await view.show(interaction, f"⛔ {exc}")
            return
        await view.write(
            interaction,
            "reset_card_give",
            view.billing.give_cards(
                view.target_id,
                count,
                days=days,
                actor_id=interaction.user.id,
                reason=self.reason.value.strip() or None,
            ),
            f"已送 {count} 張重置卡。",
        )


def price_text(model: ModelRecord, tiers: Sequence[TierInfo]) -> str:
    names = {t.id: t.name for t in tiers}
    lowest = "不限" if model.min_tier is None else names.get(model.min_tier, model.min_tier)
    return f"倍率 ×{model.multiplier:g} ・ 最低等級：{lowest}"


class PriceModal(Checked, ui.Modal, title="倍率與最低等級"):
    """模型的倍率與最低等級；只有正式計費時才有作用。"""

    def __init__(
        self,
        catalog: Catalog,
        model: ModelRecord,
        tiers: Sequence[TierInfo],
        check: Check,
        saved: Callable[[discord.Interaction], Awaitable[None]],
    ) -> None:
        super().__init__()
        self._catalog, self._model, self._check, self._saved = catalog, model, check, saved
        self.multiplier: ui.TextInput[PriceModal] = ui.TextInput(
            label="倍率（每回合扣幾點，0 = 不扣點）", default=f"{model.multiplier:g}", max_length=6
        )
        self.tier = ui.Select[PriceModal](
            custom_id="admin:billing:model_tier",
            options=[
                discord.SelectOption(label="不限", value=ANY_TIER, default=model.min_tier is None),
                *(
                    discord.SelectOption(label=t.name, value=t.id, default=t.id == model.min_tier)
                    for t in tiers[: MAX_OPTIONS - 1]
                ),
            ],
        )
        self.add_item(self.multiplier)
        self.add_item(ui.Label(text="最低等級", component=self.tier))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        picked = self.tier.values[0]
        try:
            changed = await self._catalog.set_price(
                self._model.id,
                parse_multiplier(self.multiplier.value),
                None if picked == ANY_TIER else picked,
                actor_id=interaction.user.id,
            )
        except ValueError as exc:
            await interaction.response.send_message(f"⛔ {exc}", ephemeral=True)
            return
        if changed:
            log.info(
                "admin_change",
                user_id=interaction.user.id,
                action="model_price",
                model=self._model.model_id,
            )
        await self._saved(interaction)
