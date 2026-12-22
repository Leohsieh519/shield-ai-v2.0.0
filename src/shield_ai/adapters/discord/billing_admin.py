"""`/admin` 的「💳 計費」：計費模式與等級（05 §4、#318）。

- 從「🎛️ 功能與配額」頁的按鈕打開，是另一則 ephemeral 訊息；結果顯示在畫面上方。
- 每個按鈕、選單、Modal 都重新檢查是不是 Developer（`check` 是 `/admin` 面板的檢查）。
- 規則（預設等級不能刪、沒有等級不能切到正式計費…）在 `control/billing.py` 與
  `storage/tiers.py`，寫入和稽核在同一個交易；這裡只驗證輸入格式。
- **立即切換**模式會影響所有人，要再確認一次；排程可以取消，不用確認。
"""

import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any

import discord
import structlog
from discord import ui

from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.panel import TIMEOUT_S
from shield_ai.control.billing import Billing, BillingMode, BillingStatus
from shield_ai.control.quotas import TAIPEI
from shield_ai.storage.tiers import TierInfo

log = structlog.get_logger(__name__)

Check = Callable[[discord.Interaction], Awaitable[bool]]
"""能不能操作；不能時自己回覆拒絕訊息。"""

MODES = {BillingMode.TRIAL: "試用期", BillingMode.PAID: "正式計費"}
TIER_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_NUMBER = 1_000_000
"""每天點數與高低順序的上限。"""
MAX_OPTIONS = 25
REASON_CHARS = 200
TIME_FORMAT = "%Y-%m-%d %H:%M"


def parse_number(text: str, label: str) -> int:
    text = text.strip()
    if not re.fullmatch(r"[0-9]{1,9}", text) or int(text) > MAX_NUMBER:
        raise ValueError(f"「{label}」要填 0 到 {MAX_NUMBER} 的整數")
    return int(text)


def parse_time(text: str) -> datetime | None:
    """台灣時間；空白 = `None`（立即）。"""
    if not text.strip():
        return None
    try:
        return datetime.strptime(text.strip(), TIME_FORMAT).replace(tzinfo=TAIPEI)
    except ValueError:
        raise ValueError("時間的格式要像 2027-01-01 00:00（台灣時間）") from None


def when(at: datetime) -> str:
    return at.astimezone(TAIPEI).strftime(TIME_FORMAT)


def _points(tier: TierInfo) -> str:
    return f"每天 {tier.daily_points} 點" if tier.daily_points else "點數不限"


def billing_text(status: BillingStatus, tiers: Sequence[TierInfo], note: str = "") -> str:
    lines = ["### 💳 計費", *([note] if note else []), f"**模式**：{MODES[status.mode]}"]
    if status.next is not None:
        lines.append(f"⏰ {when(status.next.at)} 切換成{MODES[status.next.mode]}")
    lines.append(f"**等級**（{len(tiers)}，由低到高）")
    lines += [
        f"- {t.name} `{t.id}`：{_points(t)} ・ 順序 {t.rank}{' ・ 預設' if t.is_default else ''}"
        for t in tiers
    ] or ["- 沒有；要先建立等級，才能切換到正式計費"]
    lines.append("-# 每回合扣的點數 = 模型的倍率。每個變更都寫進稽核日誌。")
    return "\n".join(lines)


class _Checked:
    _check: Check

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self._check(interaction)


class BillingView(_Checked, ui.LayoutView):
    def __init__(self, billing: Billing, check: Check) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self.billing, self._check = billing, check
        self.status = BillingStatus(BillingMode.TRIAL)
        self.tiers: list[TierInfo] = []
        self.tier_id: str | None = None
        """選單選到的等級。"""
        self.pending: tuple[BillingMode, str | None] | None = None
        """等待確認的立即切換：（模式, 原因）。"""
        self.note = ""

    async def load(self) -> "BillingView":
        self.status = await self.billing.status()
        self.tiers = await self.billing.tiers()
        return self.render()

    def tier(self) -> TierInfo | None:
        return next((t for t in self.tiers if t.id == self.tier_id), None)

    def render(self) -> "BillingView":
        self.clear_items()
        if self.pending is not None:
            self.add_item(self._confirm_box(self.pending[0]))
            return self
        style = discord.ButtonStyle
        items: list[ui.Item[BillingView]] = [
            ui.TextDisplay(billing_text(self.status, self.tiers, self.note))
        ]
        mode = [self._button("mode", "🔁 切換模式…", style.primary, self._mode)]
        if self.status.next is not None:
            mode.append(self._button("unschedule", "取消排程", style.secondary, self._unschedule))
        items.append(ui.ActionRow(*mode))
        if self.tiers:
            items.append(
                self._select(
                    "tier",
                    "選等級來修改或刪除…",
                    [
                        discord.SelectOption(
                            label=t.name, value=t.id, description=_points(t), default=t == tier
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
                self._button("tier_del", "🗑️ 刪除", style.danger, self._delete_tier, no_tier),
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
                text += f"沒有授予的人是「{default.name}」（{_points(default)}）。"
        else:
            text += "所有人從下一次提問開始不再扣點，也不限制等級。"
        if self.status.next is not None:
            text += "\n原本的排程會一起取消。"
        text += "\n-# 進行中的任務照原本的規則跑完。每日回合數、預算等上限不受影響。"
        style = discord.ButtonStyle
        return ui.Container(
            ui.TextDisplay(text),
            ui.ActionRow(
                self._button("confirm", "確定切換", style.danger, self._confirm),
                self._button("cancel", "取消", style.secondary, self._cancel),
            ),
            accent_color=theme.RED,
        )

    def _button(
        self,
        action: str,
        label: str,
        style: discord.ButtonStyle,
        callback: Callable[[discord.Interaction], Awaitable[None]],
        disabled: bool = False,
    ) -> ui.Button["BillingView"]:
        button = ui.Button[BillingView](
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
    ) -> ui.ActionRow["BillingView"]:
        select = ui.Select[BillingView](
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
        self.tier_id = _picked(interaction)
        await self.show(interaction)

    async def _add_tier(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TierModal(self, None))

    async def _edit_tier(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TierModal(self, self.tier()))

    async def _delete_tier(self, interaction: discord.Interaction) -> None:
        assert self.tier_id is not None
        await self.write(
            interaction,
            "tier_delete",
            self.billing.delete_tier(self.tier_id, actor_id=interaction.user.id),
            f"已刪除等級 `{self.tier_id}`。",
        )


def _picked(interaction: discord.Interaction) -> str:
    data: dict[str, Any] = dict(interaction.data or {})
    return str(data["values"][0])


class ModeModal(_Checked, ui.Modal, title="切換計費模式"):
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


class TierModal(_Checked, ui.Modal):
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
            label="每天的點數（0 = 不限）",
            max_length=9,
            default=str(tier.daily_points) if tier else None,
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
            tier = TierInfo(
                await self._id(),
                " ".join(self.name.value.split()),
                parse_number(self.rank.value, "高低順序"),
                parse_number(self.points.value, "每天的點數"),
                self.default.values == ["yes"],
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
