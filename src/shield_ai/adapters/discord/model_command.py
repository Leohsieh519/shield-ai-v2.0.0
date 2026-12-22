"""`/模型`：使用者選自己要用的模型（05 §3、#91）。

選了就存成使用者的**全域**偏好，Router 下一次回答就會先用它（#89）。選的模型被停用時，
Router 自動改用 `default` 角色，這裡也會提示。回覆是 ephemeral，面板不是持久 view。

正式計費時另外顯示等級與今天剩下的點數，等級不夠的模型標 🔒、選了會被拒絕（#318）。
這裡只是提示，真正的限制在回合開始時（`agent/billing.py`）。有重置卡時可以在這裡使用，按兩次才會扣。

`scope:conversation`、伺服器限制可選模型是 P2。
"""

import functools
from collections.abc import Awaitable, Callable, Collection, Sequence
from typing import Any, NamedTuple, Protocol

import discord
import structlog
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.inbound import user_ref
from shield_ai.adapters.discord.ui import theme
from shield_ai.control.billing import Allowance
from shield_ai.control.quotas import NO_LIMIT
from shield_ai.providers.catalog import Catalog
from shield_ai.storage.catalog import ModelRecord
from shield_ai.storage.resets import Card

log = structlog.get_logger(__name__)

TurnsToday = Callable[[int], Awaitable[tuple[int, int]]]
"""使用者 id → `(今天用了幾次, 每日上限)`；上限 0 = 不限制。"""


class Account(Protocol):
    """等級、點數與重置卡（`control.billing.Billing`）。"""

    async def allowance(
        self, user_id: int, guild_id: int | None, role_ids: Collection[int]
    ) -> Allowance | None:
        """試用期是 None。"""
        ...

    async def cards(self, user_id: int) -> Sequence[Card]: ...

    async def use_card(self, user_id: int, card_id: int) -> None: ...


class Usage(NamedTuple):
    """畫面上的用量；用了重置卡之後重新讀。"""

    turns: tuple[int, int]
    allowance: Allowance | None = None
    cards: Sequence[Card] = ()


UseCard = Callable[[discord.Interaction, Card], Awaitable[Usage]]
"""用掉一張並回傳新的用量；不能用時丟 `ValueError`。"""

LOCKED = "你的等級不能使用這個模型。"
FOLLOW_DEFAULT = "default"
MAX_OPTIONS = 25
MODELS_PER_PAGE = MAX_OPTIONS - 1
"""每頁第一項固定是「跟隨預設」。"""
TIMEOUT_S = 10 * 60


def _allowed(model: ModelRecord, allowance: Allowance | None) -> bool:
    return allowance is None or allowance.allows(model.min_tier)


def current_model(
    catalog: Catalog, pref: int | None, allowance: Allowance | None = None
) -> tuple[ModelRecord | None, bool]:
    """`(這次會用的模型, 是不是使用者選的)`；和 Router 的順序、等級的限制一致。"""
    if (
        pref is not None
        and (model := catalog.model(pref)) is not None
        and catalog.usable(model)
        and _allowed(model, allowance)
    ):
        return model, True
    default = [m for m in catalog.role("default") if _allowed(m, allowance)]
    return (default[0] if default else None), False


def points_text(allowance: Allowance, model: ModelRecord | None) -> str:
    tier, used = allowance.tier, allowance.used / 10
    daily = allowance.daily_points
    if daily == 0:
        return f"等級：**{tier.name}**，點數不限。"
    left = max(daily - used, 0)
    lines = [
        f"等級：**{tier.name}**，今天剩下 {left:g} / {daily} 點"
        "（每次回答扣模型的倍率，台灣時間午夜重新計算）。"
    ]
    offers = [f"每天多 {allowance.bonus} 點"] if allowance.bonus else []
    if allowance.discount:
        offers.append(f"每次少扣 {allowance.discount}%")
    if offers:
        lines.append(f"-# 🎉 試用活動：{'、'.join(offers)}。")
    if model is not None and not allowance.affords(allowance.cost(model.multiplier)):
        lines.append("-# 點數不夠用這個模型，會改用倍率最低的模型回答。")
    return "\n".join(lines)


def cards_text(cards: Sequence[Card]) -> str:
    first = cards[0].expires_at
    until = "" if first is None else f"，最近一張 {discord.utils.format_dt(first, 'R')}到期"
    return f"🎫 重置卡 {len(cards)} 張{until}：把今天的點數與次數重新計算。"


def page_text(
    catalog: Catalog,
    pref: int | None,
    turns: tuple[int, int],
    allowance: Allowance | None = None,
) -> str:
    model, chosen = current_model(catalog, pref, allowance)
    name = model.display_name if model is not None else "（目前沒有可用的模型）"
    lines = ["## 🧠 模型", f"目前使用：**{name}**（{'你選的' if chosen else '預設'}）"]
    if pref is not None and not chosen:
        picked = catalog.model(pref)
        picked_name = picked.display_name if picked is not None else "你選的模型"
        locked = picked is not None and catalog.usable(picked)
        why = "需要更高的等級" if locked else "目前停用"
        lines.append(f"-# {picked_name} {why}，先用預設的模型回答。")
    if allowance is not None:
        lines.append(points_text(allowance, model))
    used, limit = turns
    if limit == NO_LIMIT:
        lines.append(f"今天已經問了 {used} 次（不限次數）。")
    else:
        lines.append(f"今天已經問了 {used} / {limit} 次（台灣時間午夜重新計算）。")
    return "\n".join(lines)


def model_options(
    catalog: Catalog, pref: int | None, allowance: Allowance | None = None, page: int = 0
) -> list[discord.SelectOption]:
    default = [m for m in catalog.role("default") if _allowed(m, allowance)]
    default_name = default[0].display_name if default else "無"
    options = [
        discord.SelectOption(
            label=f"跟隨預設（目前是 {default_name}）"[:100],
            value=FOLLOW_DEFAULT,
            default=pref is None,
        )
    ]
    start = page * MODELS_PER_PAGE
    for m in catalog.chat_models()[start : start + MODELS_PER_PAGE]:
        lock = "" if _allowed(m, allowance) else "🔒 需要更高的等級 ・ "
        options.append(
            discord.SelectOption(
                label=m.display_name[:100],
                value=str(m.id),
                description=f"{lock}倍率 ×{m.multiplier:g}",
                default=m.id == pref,
            )
        )
    return options


class ModelPicker(ui.LayoutView):
    def __init__(
        self,
        catalog: Catalog,
        pref: int | None,
        turns: tuple[int, int],
        allowance: Allowance | None = None,
        cards: Sequence[Card] = (),
        use_card: UseCard | None = None,
    ) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._catalog = catalog
        self._turns, self._allowance, self._cards = turns, allowance, cards
        self._use_card = use_card
        self._confirming = False
        """按過一次「使用重置卡」，等第二次。"""
        self._pref = pref
        picked = [m.id for m in catalog.chat_models()]
        # 打開時停在目前選的模型那一頁
        self._page = picked.index(pref) // MODELS_PER_PAGE if pref in picked else 0
        self.render(pref)

    def render(self, pref: int | None) -> "ModelPicker":
        self.clear_items()
        self._pref = pref
        pages = max(1, -(-len(self._catalog.chat_models()) // MODELS_PER_PAGE))
        self._page = min(self._page, pages - 1)  # 面板開著時模型變少
        where = f"（{self._page + 1} / {pages}）" if pages > 1 else ""
        select = ui.Select[ModelPicker](
            placeholder=f"選擇要使用的模型{where}",
            options=model_options(self._catalog, pref, self._allowance, self._page),
            custom_id="model:pick",
        )
        select.callback = self._picked  # type: ignore[method-assign]
        self.add_item(
            ui.Container(
                ui.TextDisplay(page_text(self._catalog, pref, self._turns, self._allowance)),
                ui.ActionRow(select),
                *([self._pager(pages)] if pages > 1 else []),
                *(self._card_items() if self._cards and self._allowance is not None else []),
                accent_color=theme.BLUE,
            )
        )
        return self

    def _card_items(self) -> list[ui.Item["ModelPicker"]]:
        button = ui.Button[ModelPicker](
            label="確定使用 1 張" if self._confirming else "使用重置卡",
            style=discord.ButtonStyle.danger if self._confirming else discord.ButtonStyle.secondary,
            custom_id="model:card",
        )
        button.callback = self._card  # type: ignore[method-assign]
        return [ui.TextDisplay(cards_text(self._cards)), ui.ActionRow(button)]

    async def _card(self, interaction: discord.Interaction) -> None:
        self._confirming = not self._confirming
        if not self._confirming:
            assert self._use_card is not None
            try:
                usage = await self._use_card(interaction, self._cards[0])
            except ValueError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
            self._turns, self._allowance, self._cards = usage
        await interaction.response.edit_message(view=self.render(self._pref))

    def _pager(self, pages: int) -> ui.ActionRow["ModelPicker"]:
        prev = ui.Button[ModelPicker](
            label="◀ 上一頁", custom_id="model:prev", disabled=self._page == 0
        )
        nxt = ui.Button[ModelPicker](
            label="▶ 下一頁", custom_id="model:next", disabled=self._page == pages - 1
        )
        prev.callback = functools.partial(self._turn, -1)  # type: ignore[method-assign]
        nxt.callback = functools.partial(self._turn, 1)  # type: ignore[method-assign]
        return ui.ActionRow(prev, nxt)

    async def _turn(self, step: int, interaction: discord.Interaction) -> None:
        self._page = max(0, self._page + step)
        await interaction.response.edit_message(view=self.render(self._pref))

    async def _picked(self, interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        value = str((data.get("values") or [FOLLOW_DEFAULT])[0])
        pref = None if value == FOLLOW_DEFAULT else int(value)
        if pref is not None and pref not in {m.id for m in self._catalog.chat_models()}:
            # 面板開著的時候模型被停用了
            await interaction.response.send_message("這個模型目前不能使用。", ephemeral=True)
            return
        picked = None if pref is None else self._catalog.model(pref)
        if picked is not None and not _allowed(picked, self._allowance):
            await interaction.response.send_message(LOCKED, ephemeral=True)
            return
        await self._catalog.set_user_pref(interaction.user.id, pref)
        log.info("model_pref_set", user_id=interaction.user.id, model=pref)
        await interaction.response.edit_message(view=self.render(pref))


def make_model_opener(
    catalog: Catalog, turns_today: TurnsToday, account: Account
) -> Callable[[discord.Interaction], Awaitable[None]]:
    """開啟按的人自己的模型選單（ephemeral）；`/模型` 和 `/設定` 的「🤖 模型與助理」共用。"""

    async def usage(interaction: discord.Interaction) -> Usage:
        user_id = interaction.user.id
        roles = user_ref(interaction.user).role_ids
        # 先讀等級：這時候可能會領到送重置卡的活動
        allowance = await account.allowance(user_id, interaction.guild_id, roles)
        return Usage(await turns_today(user_id), allowance, await account.cards(user_id))

    async def use_card(interaction: discord.Interaction, card: Card) -> Usage:
        await account.use_card(interaction.user.id, card.id)
        log.info("reset_card_used", user_id=interaction.user.id)
        return await usage(interaction)

    async def open_picker(interaction: discord.Interaction) -> None:
        pref = await catalog.user_pref(interaction.user.id)
        view = ModelPicker(catalog, pref, *await usage(interaction), use_card)
        await interaction.response.send_message(view=view, ephemeral=True)

    return open_picker


def make_model_command(
    catalog: Catalog, turns_today: TurnsToday, account: Account
) -> app_commands.Command[Any, ..., None]:
    open_picker = make_model_opener(catalog, turns_today, account)

    @app_commands.command(name=locale_str("model", zh_TW="模型"), description="選擇回答你的模型")
    # 和 `/問` 一樣，使用者安裝的 App 也能用
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def model(interaction: discord.Interaction) -> None:
        await open_picker(interaction)

    return model
