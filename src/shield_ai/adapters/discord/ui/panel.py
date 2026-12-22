"""多頁 ephemeral 管理面板的框架（docs/07-interaction-ui.md §2、§8、§9，#118）。

`/admin`、`/設定`、`/伺服器設定`、`/記憶` 共用：
- 一個 `Panel` 有多個 `Page`；看得到哪些頁由角色決定，用頁面選單切換。
- 面板是 Components V2 的 ephemeral 訊息，不是持久 view：interaction 只能在 15 分鐘內編輯，
  所以 `TIMEOUT_S` 後按鈕失效，重新下指令即可。
- 元件的 `custom_id` 用 `ids.encode`：`sa:1:panel:<面板>:<頁>.<動作>`。
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import discord
import structlog
from discord import ui

from shield_ai.adapters.discord.errors import DISCORD_ERRORS, reason
from shield_ai.adapters.discord.ui import ids, theme

log = structlog.get_logger(__name__)

Role = Literal["developer", "guild_admin", "user"]
"""暫時的角色型別；`control/access.py` 的 `Role` 定好後改用那個（#118）。"""

TIMEOUT_S = 14 * 60
"""ephemeral 面板靠 interaction 編輯，15 分鐘後就改不了；提早一分鐘停止接收。"""
ACTION = "panel"
"""`ids.encode` 的動作欄位：表示這是面板的元件。"""
SWITCH = "page"
"""頁面選單的動作名稱；頁面自己的動作不要用這個名字。"""


@dataclass(frozen=True, slots=True)
class Page[V: PanelView]:
    key: str
    label: str
    emoji: str
    visible: Callable[[Role], bool]
    render: Callable[[V], Sequence[ui.Item[Any]]]
    """面板 view → 這一頁的元件（放在面板的 Container 裡、頁面選單上方）。"""


@dataclass(frozen=True, slots=True)
class Panel[V: PanelView]:
    name: str
    pages: tuple[Page[V], ...]

    def pages_for(self, role: Role) -> list[Page[V]]:
        return [p for p in self.pages if p.visible(role)]

    def page(self, key: str, role: Role) -> Page[V] | None:
        """角色看得到的那一頁；看不到或不存在時回傳 `None`。"""
        return next((p for p in self.pages_for(role) if p.key == key), None)


@dataclass(frozen=True, slots=True)
class PanelId:
    panel: str
    page: str
    action: str


def encode(panel: str, page: str, action: str) -> str:
    """面板元件的 `custom_id`。欄位不合法是程式錯誤，直接拋出 `ValueError`。"""
    if "." in page:
        raise ValueError("頁面名稱不能含有 '.'")
    return ids.encode(ACTION, panel, f"{page}.{action}")


def decode(custom_id: str) -> PanelId | None:
    """解析面板元件的 `custom_id`；不是目前版本的面板格式時回傳 `None`。"""
    parsed = ids.decode(custom_id)
    if parsed is None or parsed.expired or parsed.action != ACTION:
        return None
    page, sep, action = parsed.param.partition(".")
    if not sep or not page or not action:
        return None
    return PanelId(parsed.session_id, page, action)


class PanelView(ui.LayoutView):
    """面板本身：目前這一頁的元件 + 頁面選單。各面板繼承它，加上自己的資料與按鈕 callback。"""

    def __init__(self, panel: Panel[Any], role: Role) -> None:
        super().__init__(timeout=TIMEOUT_S)
        self.panel, self.role = panel, role
        self.page: Page[Any] = panel.pages_for(role)[0]
        """目前顯示的頁；一開始是角色看得到的第一頁。"""
        self.origin: discord.Interaction | None = None
        """開面板的 interaction：其他步驟改完後用它更新面板。"""

    def custom_id(self, action: str) -> str:
        """目前這一頁的元件 `custom_id`。"""
        return encode(self.panel.name, self.page.key, action)

    def render(self) -> "PanelView":
        self.clear_items()
        switch = ui.Select[PanelView](
            placeholder="切換頁面…",
            custom_id=self.custom_id(SWITCH),
            options=[
                discord.SelectOption(
                    label=p.label, value=p.key, emoji=p.emoji, default=p is self.page
                )
                for p in self.panel.pages_for(self.role)
            ],
        )
        switch.callback = self._switch  # type: ignore[method-assign]
        self.add_item(
            ui.Container(
                *self.page.render(self),
                ui.Separator(),
                ui.ActionRow(switch),
                accent_color=theme.SLATE_BLUE,
            )
        )
        return self

    async def refresh(self) -> None:
        """用開面板的 interaction 重畫（例如從另外開的選單或 Modal 改完設定之後）。"""
        if self.origin is None:
            return
        try:
            await self.origin.edit_original_response(view=self.render())
        except DISCORD_ERRORS as exc:
            log.warning("更新面板失敗", panel=self.panel.name, status=reason(exc))

    async def _switch(self, interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        values = data.get("values") or [""]
        # 選單只列出看得到的頁；看不到的頁（例如被偽造的值）就留在原本那頁
        self.page = self.panel.page(str(values[0]), self.role) or self.page
        await interaction.response.edit_message(view=self.render())
