"""`/伺服器設定` 的「伺服器人設」頁：bot 在這個伺服器怎麼說話（10 §7、#734）。

權限由面板檢查（限「管理伺服器」），Modal 送出時再檢查一次；存之前經過內容審查。
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

import discord
from discord import ui

from shield_ai.control.flags import Flags
from shield_ai.memory.guild import MAX_PERSONA_CHARS, MAX_PERSONA_NAME, PERSONA_FLAG

if TYPE_CHECKING:
    from shield_ai.adapters.discord.server import ServerPanel

Screen = Callable[[discord.Interaction, str], Awaitable[str | None]]
"""內容審查：可以存時是 None，否則是給使用者看的原因。"""
INTRO = (
    "決定 AI 在這個伺服器的名字、個性和語氣，每次回答都會套用。\n"
    "-# 成員自己在 `/設定` 調過的說話方式、或選了自訂助理時，以成員的為準。"
    "不能改變安全規則、政治中立與權限；被問到時，AI 仍然會說自己是輝盾 AI。"
)
NONE = "目前沒有設定，AI 用平常的方式說話。"
CLOSED = "⚠️ 這個功能目前沒有開放，寫好的人設會留著，開放後才會套用。"
CHECKING = "⏳ 正在檢查內容…"
SAVED = "✅ 已儲存，下一次回答開始套用。"
CLEARED = "↩️ 已恢復平常的說話方式。"
EMPTY_CONTENT = "名字和人設都要填。"


class PersonaPage:
    """一個面板的「伺服器人設」頁。"""

    def __init__(self, screen: Screen, flags: Flags) -> None:
        self._screen, self._flags = screen, flags
        self._open = True
        self._notice = ""
        self._current: tuple[str, str] | None = None

    async def load(self, view: "ServerPanel") -> None:
        config = await view.settings.config(view.guild_id)
        self._current = config.persona
        self._open = await self._flags.enabled(
            PERSONA_FLAG, guild_id=view.guild_id, channel_id=None, user_id=None
        )

    def items(self, view: "ServerPanel") -> Sequence[ui.Item[Any]]:
        notice, self._notice = self._notice, ""
        head = ["## 🎨 伺服器人設", INTRO, *([] if self._open else [CLOSED]), notice]
        escape = discord.utils.escape_markdown
        current = (
            NONE
            if self._current is None
            else f"**{escape(self._current[0])}**\n{escape(self._current[1])}"
        )
        edit: ui.Button[Any] = ui.Button(
            emoji="✏️", label="設定人設", custom_id=view.custom_id("persona_edit")
        )
        reset: ui.Button[Any] = ui.Button(
            emoji="↩️",
            label="恢復預設",
            custom_id=view.custom_id("persona_reset"),
            disabled=self._current is None,
        )

        async def show(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(PersonaModal(self, view, self._current))

        async def clear(interaction: discord.Interaction) -> None:
            await view.settings.set_persona(view.guild_id, None, interaction.user.id)
            self._notice = CLEARED
            await self.load(view)
            await interaction.response.edit_message(view=view.render())

        edit.callback = show  # type: ignore[method-assign]
        reset.callback = clear  # type: ignore[method-assign]
        return [
            ui.TextDisplay("\n".join(h for h in head if h)),
            ui.TextDisplay(current),
            ui.ActionRow(edit, reset),
        ]

    async def submit(
        self, view: "ServerPanel", interaction: discord.Interaction, name: str, text: str
    ) -> None:
        name, text = " ".join(name.split()), text.strip()
        # 審查鏈換備援時可能超過 Discord 的 3 秒回應期限：先回應
        self._notice = CHECKING
        await interaction.response.edit_message(view=view.render())
        problem = (
            await self._screen(interaction, f"{name}\n\n{text}") if name and text else EMPTY_CONTENT
        )
        if problem is None:
            await view.settings.set_persona(view.guild_id, (name, text), interaction.user.id)
            await self.load(view)
        self._notice = problem or SAVED
        await interaction.edit_original_response(view=view.render())


class PersonaModal(ui.Modal, title="設定伺服器人設"):
    def __init__(
        self, page: PersonaPage, view: "ServerPanel", current: tuple[str, str] | None
    ) -> None:
        super().__init__()
        self._page, self._view = page, view
        self.name: ui.TextInput[Any] = ui.TextInput(
            label="名字",
            placeholder="小盾",
            default=current[0] if current else None,
            max_length=MAX_PERSONA_NAME,
        )
        self.text: ui.TextInput[Any] = ui.TextInput(
            label="個性與語氣",
            style=discord.TextStyle.paragraph,
            placeholder="你是這個遊戲社群的小管家，活潑、愛開玩笑，會用玩家的說法。回答簡短。",
            default=current[1] if current else None,
            max_length=MAX_PERSONA_CHARS,
        )
        self.add_item(self.name)
        self.add_item(self.text)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self._view.interaction_check(interaction)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._page.submit(self._view, interaction, self.name.value, self.text.value)
