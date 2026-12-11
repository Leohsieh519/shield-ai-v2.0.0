"""`/模型`：使用者選自己要用的模型（05 §3、#91）。

選了就存成使用者的**全域**偏好，Router 下一次回答就會先用它（#89）。選的模型被停用時，
Router 自動改用 `default` 角色，這裡也會提示。回覆是 ephemeral，面板不是持久 view。

`scope:conversation`、伺服器限制可選模型是 P2，等級是 P3。
"""

from collections.abc import Awaitable, Callable
from typing import Any

import discord
import structlog
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.ui import theme
from shield_ai.control.quotas import NO_LIMIT
from shield_ai.providers.catalog import Catalog
from shield_ai.storage.catalog import ModelRecord

log = structlog.get_logger(__name__)

TurnsToday = Callable[[int], Awaitable[tuple[int, int]]]
"""使用者 id → `(今天用了幾次, 每日上限)`；上限 0 = 不限制。"""

FOLLOW_DEFAULT = "default"
MAX_OPTIONS = 25
TIMEOUT_S = 10 * 60


def current_model(catalog: Catalog, pref: int | None) -> tuple[ModelRecord | None, bool]:
    """`(這次會用的模型, 是不是使用者選的)`；和 Router 的順序一致。"""
    if pref is not None and (model := catalog.model(pref)) is not None and catalog.usable(model):
        return model, True
    default = catalog.role("default")
    return (default[0] if default else None), False


def page_text(catalog: Catalog, pref: int | None, turns: tuple[int, int]) -> str:
    model, chosen = current_model(catalog, pref)
    name = model.display_name if model is not None else "（目前沒有可用的模型）"
    lines = ["## 🧠 模型", f"目前使用：**{name}**（{'你選的' if chosen else '預設'}）"]
    if pref is not None and not chosen:
        picked = catalog.model(pref)
        picked_name = picked.display_name if picked is not None else "你選的模型"
        lines.append(f"-# {picked_name} 目前停用，先用預設的模型回答。")
    used, limit = turns
    if limit == NO_LIMIT:
        lines.append(f"今天已經問了 {used} 次（不限次數）。")
    else:
        lines.append(f"今天已經問了 {used} / {limit} 次（台灣時間午夜重新計算）。")
    return "\n".join(lines)


def model_options(catalog: Catalog, pref: int | None) -> list[discord.SelectOption]:
    default = catalog.role("default")
    default_name = default[0].display_name if default else "無"
    options = [
        discord.SelectOption(
            label=f"跟隨預設（目前是 {default_name}）"[:100],
            value=FOLLOW_DEFAULT,
            default=pref is None,
        )
    ]
    for m in catalog.chat_models()[: MAX_OPTIONS - 1]:
        options.append(
            discord.SelectOption(
                label=m.display_name[:100],
                value=str(m.id),
                description=f"倍率 ×{m.multiplier:g}",
                default=m.id == pref,
            )
        )
    return options


class ModelPicker(ui.LayoutView):
    def __init__(self, catalog: Catalog, pref: int | None, turns: tuple[int, int]) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self._catalog = catalog
        self._turns = turns
        self.render(pref)

    def render(self, pref: int | None) -> "ModelPicker":
        self.clear_items()
        select = ui.Select[ModelPicker](
            placeholder="選擇要使用的模型",
            options=model_options(self._catalog, pref),
            custom_id="model:pick",
        )
        select.callback = self._picked  # type: ignore[method-assign]
        self.add_item(
            ui.Container(
                ui.TextDisplay(page_text(self._catalog, pref, self._turns)),
                ui.ActionRow(select),
                accent_color=theme.BLUE,
            )
        )
        return self

    async def _picked(self, interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        value = str((data.get("values") or [FOLLOW_DEFAULT])[0])
        pref = None if value == FOLLOW_DEFAULT else int(value)
        if pref is not None and pref not in {m.id for m in self._catalog.chat_models()}:
            # 面板開著的時候模型被停用了
            await interaction.response.send_message("這個模型目前不能使用。", ephemeral=True)
            return
        await self._catalog.set_user_pref(interaction.user.id, pref)
        log.info("model_pref_set", user_id=interaction.user.id, model=pref)
        await interaction.response.edit_message(view=self.render(pref))


def make_model_opener(
    catalog: Catalog, turns_today: TurnsToday
) -> Callable[[discord.Interaction], Awaitable[None]]:
    """開啟按的人自己的模型選單（ephemeral）；`/模型` 和 `/設定` 的「🤖 模型與助理」共用。"""

    async def open_picker(interaction: discord.Interaction) -> None:
        user_id = interaction.user.id
        pref = await catalog.user_pref(user_id)
        view = ModelPicker(catalog, pref, await turns_today(user_id))
        await interaction.response.send_message(view=view, ephemeral=True)

    return open_picker


def make_model_command(
    catalog: Catalog, turns_today: TurnsToday
) -> app_commands.Command[Any, ..., None]:
    open_picker = make_model_opener(catalog, turns_today)

    @app_commands.command(name=locale_str("model", zh_TW="模型"), description="選擇回答你的模型")
    # 和 `/問` 一樣，使用者安裝的 App 也能用
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def model(interaction: discord.Interaction) -> None:
        await open_picker(interaction)

    return model
