"""`/伺服器設定` 的「伺服器資料」頁：管理員寫給 bot 看的群規、活動、名詞、常見問題（10 §7、#734）。

權限由面板檢查（`ServerPanel`，限「管理伺服器」），Modal 送出時再檢查一次。
存之前經過內容審查，審查無法使用時不存。
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any

import discord
from discord import ui

from shield_ai.control.flags import Flags
from shield_ai.memory.guild import GUILD_FLAG, MAX_ENTRIES, MAX_ENTRY_CHARS, GuildInfoStore
from shield_ai.memory.store import MemoryFull, StoredMemory

if TYPE_CHECKING:
    from shield_ai.adapters.discord.server import ServerPanel

Screen = Callable[[discord.Interaction, str], Awaitable[str | None]]
"""內容審查：可以存時是 None，否則是給使用者看的原因。"""
PAGE_SIZE = 15
LINE_CHARS = 80
INTRO = (
    "寫給 AI 看的資料：群規、活動、專有名詞、常見問題。成員在這個伺服器問到相關的事時，"
    "AI 會照這裡的內容回答。\n"
    "-# 一件事寫一條比較容易找到。所有成員都問得到，不要寫密碼或個人資料。"
)
EMPTY = "還沒有資料。例如：「禁止貼其他伺服器的邀請連結」「每週五晚上八點在語音頻道玩遊戲」。"
CLOSED = "⚠️ 這個功能目前沒有開放，寫好的資料會留著，開放後才會用到。"
CHECKING = "⏳ 正在檢查內容…"
SAVED = "✅ 已儲存。"
DELETED = "🗑 已刪除。"
GONE = "這條資料已經不在了。"
EMPTY_CONTENT = "內容不能是空白的。"
FULL = f"最多 {MAX_ENTRIES} 條，請先刪除一些不需要的。"


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class InfoPage:
    """一個面板的「伺服器資料」頁：目前在第幾頁、打開哪一條。"""

    def __init__(self, store: GuildInfoStore, screen: Screen, flags: Flags, guild_id: int) -> None:
        self._store, self._screen, self._flags = store, screen, flags
        self._guild_id = guild_id
        self._entries: list[StoredMemory] = []
        self._open = True
        self._offset = 0
        self._selected: int | None = None
        self._notice = ""

    async def load(self) -> None:
        """重新讀資料；開面板與每次改完都要做。"""
        self._entries = await self._store.entries(self._guild_id)
        self._open = await self._flags.enabled(
            GUILD_FLAG, guild_id=self._guild_id, channel_id=None, user_id=None
        )
        last = max(len(self._entries) - 1, 0) // PAGE_SIZE * PAGE_SIZE
        self._offset = min(self._offset, last)

    def items(self, view: "ServerPanel") -> Sequence[ui.Item[Any]]:
        notice, self._notice = self._notice, ""
        chosen = next((e for e in self._entries if e.id == self._selected), None)
        if chosen is not None:
            return self._detail(view, chosen, notice)
        self._selected = None
        head = [f"## 🏠 伺服器資料（{len(self._entries)} / {MAX_ENTRIES}）", INTRO]
        if not self._open:
            head.append(CLOSED)
        if notice:
            head.append(notice)
        shown = self._entries[self._offset : self._offset + PAGE_SIZE]
        lines = [
            f"{n}. {discord.utils.escape_markdown(_short(e.content, LINE_CHARS))}"
            for n, e in enumerate(shown, self._offset + 1)
        ]
        items: list[ui.Item[Any]] = [
            ui.TextDisplay("\n".join(head)),
            ui.TextDisplay("\n".join(lines) or EMPTY),
        ]
        if shown:
            pick: ui.Select[Any] = ui.Select(
                custom_id=view.custom_id("info_pick"),
                placeholder="選一條來修改或刪除…",
                options=[
                    discord.SelectOption(label=f"{n}. {_short(e.content, 90)}", value=str(e.id))
                    for n, e in enumerate(shown, self._offset + 1)
                ],
            )

            async def picked(interaction: discord.Interaction) -> None:
                self._selected = int(pick.values[0])
                await self._redraw(view, interaction)

            pick.callback = picked  # type: ignore[method-assign]
            items.append(ui.ActionRow(pick))
        row = [self._button(view, "➕", "新增", "info_add", self._form(view, None))]
        if len(self._entries) > PAGE_SIZE:
            first, last = self._offset == 0, self._offset + PAGE_SIZE >= len(self._entries)
            row += [
                self._button(view, "◀", None, "info_prev", self._move(view, -PAGE_SIZE), first),
                self._button(view, "▶", None, "info_next", self._move(view, PAGE_SIZE), last),
            ]
        return [*items, ui.ActionRow(*row)]

    def _detail(
        self, view: "ServerPanel", entry: StoredMemory, notice: str
    ) -> Sequence[ui.Item[Any]]:
        async def delete(interaction: discord.Interaction) -> None:
            done = await self._store.delete(self._guild_id, entry.id, interaction.user.id)
            self._selected, self._notice = None, DELETED if done else GONE
            await self._redraw(view, interaction)

        async def back(interaction: discord.Interaction) -> None:
            self._selected = None
            await self._redraw(view, interaction)

        remove = self._button(view, "🗑", "刪除", "info_delete", delete)
        remove.style = discord.ButtonStyle.danger
        return [
            ui.TextDisplay("## 🏠 這條資料" + (f"\n{notice}" if notice else "")),
            ui.TextDisplay(discord.utils.escape_markdown(entry.content)),
            ui.ActionRow(
                self._button(view, "✏️", "修改", "info_edit", self._form(view, entry)),
                remove,
                self._button(view, "↩️", "返回", "info_back", back),
            ),
        ]

    @staticmethod
    def _button(
        view: "ServerPanel",
        emoji: str,
        label: str | None,
        action: str,
        callback: Callable[[discord.Interaction], Awaitable[None]],
        disabled: bool = False,
    ) -> ui.Button[Any]:
        button: ui.Button[Any] = ui.Button(
            emoji=emoji, label=label, custom_id=view.custom_id(action), disabled=disabled
        )
        button.callback = callback  # type: ignore[method-assign,assignment]
        return button

    async def _redraw(self, view: "ServerPanel", interaction: discord.Interaction) -> None:
        await self.load()
        await interaction.response.edit_message(view=view.render())

    def _move(
        self, view: "ServerPanel", step: int
    ) -> Callable[[discord.Interaction], Awaitable[None]]:
        async def move(interaction: discord.Interaction) -> None:
            self._offset = max(0, self._offset + step)
            await self._redraw(view, interaction)

        return move

    def _form(
        self, view: "ServerPanel", entry: StoredMemory | None
    ) -> Callable[[discord.Interaction], Awaitable[None]]:
        async def show(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(InfoModal(self, view, entry))

        return show

    async def submit(
        self,
        view: "ServerPanel",
        interaction: discord.Interaction,
        entry_id: int | None,
        content: str,
    ) -> None:
        """新增（`entry_id` 是 None）或修改；審查沒過就不存。"""
        content = " ".join(content.split())
        # 審查鏈換備援時可能超過 Discord 的 3 秒回應期限：先回應
        self._notice = CHECKING
        await interaction.response.edit_message(view=view.render())
        problem = await self._screen(interaction, content) if content else EMPTY_CONTENT
        self._notice = problem or await self._save(entry_id, content, interaction.user.id)
        await self.load()
        await interaction.edit_original_response(view=view.render())

    async def _save(self, entry_id: int | None, content: str, actor_id: int) -> str:
        if entry_id is not None:
            edited = await self._store.edit(self._guild_id, entry_id, content, actor_id)
            return SAVED if edited else GONE
        try:
            await self._store.add(self._guild_id, content, actor_id)
        except MemoryFull:
            return FULL
        self._offset = MAX_ENTRIES  # 新的在最後：`load` 會換到最後一頁
        return SAVED


class InfoModal(ui.Modal):
    def __init__(self, page: InfoPage, view: "ServerPanel", entry: StoredMemory | None) -> None:
        super().__init__(title="新增伺服器資料" if entry is None else "修改伺服器資料")
        self._page, self._view = page, view
        self._id = None if entry is None else entry.id
        self.content: ui.TextInput[Any] = ui.TextInput(
            label="內容（一件事寫一條）",
            style=discord.TextStyle.paragraph,
            placeholder="例如：禁止貼其他伺服器的邀請連結，違規會禁言一天",
            default=None if entry is None else entry.content,
            max_length=MAX_ENTRY_CHARS,
        )
        self.add_item(self.content)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self._view.interaction_check(interaction)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._page.submit(self._view, interaction, self._id, self.content.value)
