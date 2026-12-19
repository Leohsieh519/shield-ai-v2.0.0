"""記憶的 Discord 元件（#137）。

- 回答卡「🧠 已記住」旁的「↩️ 復原」（10 §4.1）：`custom_id` 的 session 欄位放提問者、
  參數放記憶編號，只有提問者本人能復原。
- `/記憶` 面板（10 §6.2）：檢視、刪除自己的記憶，ephemeral。公開頻道不顯示 `dm_only` 的記憶。
  有推測的記憶時多一顆「📝 待確認（N）」，切到待確認頁逐條確認或說不對（#221）。
  有回顧記憶時多一顆「📜 回顧（N）」，切到回顧頁列出過去的任務、可以單筆刪除（#281）。
  前綴指令 `&記憶` 不能回 ephemeral，先回一顆「🔒 開啟（只有你看得到）」（07 §10）。

按鈕用 `DynamicItem` 依 `custom_id` 樣式比對註冊，bot 重啟後舊訊息上的按鈕也能按（07 §8）。
面板本身是 ephemeral，不是持久 view：15 分鐘內有效，之後重新開啟即可。
"""

import re
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from datetime import timedelta, timezone
from typing import Any

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.ui import ids, panel, theme
from shield_ai.agent.inbound import Scope
from shield_ai.memory.episodes import EpisodeStore, StoredEpisode
from shield_ai.memory.retrieval import visibilities
from shield_ai.memory.store import DM_ONLY, MemoryStore, StoredMemory

UNDO = "undo"

UndoHandler = Callable[[int, Sequence[int]], Awaitable[int]]
"""`(user_id, 記憶編號)` → 刪掉本人的這些記憶（`MemoryStore.undo`），回傳實際復原的條數。"""

UNDONE = "↩️ 已復原，不會記住這件事。"
ALREADY_UNDONE = "已經復原過了。"


def undo_custom_id(owner_id: int, memory_ids: Sequence[int]) -> str:
    """放不下的編號（超過 `custom_id` 長度上限）不放：一回合記住那麼多件事的情況很少見。"""
    room = ids.MAX_LENGTH - len(ids.encode(UNDO, str(owner_id)))
    param = ""
    for memory_id in memory_ids:
        longer = f"{param}-{memory_id}" if param else str(memory_id)
        if len(longer) > room:
            break
        param = longer
    return ids.encode(UNDO, str(owner_id), param)


def undo_not_owner(owner_id: int) -> str:
    return f"只有提問的 <@{owner_id}> 可以復原。"


_UNDO_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(UNDO))


def make_undo_button(undo: UndoHandler) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class UndoButton(ui.DynamicItem[ui.Button[Any]], template=_UNDO_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(
                ui.Button(label=theme.UNDO_LABEL, emoji=theme.UNDO_EMOJI, custom_id=custom_id)
            )
            parsed = ids.decode(custom_id)
            # template 已保證格式正確
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "UndoButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            owner_id = int(self.parsed.session_id)
            if interaction.user.id != owner_id:
                await interaction.response.send_message(undo_not_owner(owner_id), ephemeral=True)
                return
            memory_ids = [int(i) for i in self.parsed.param.split("-") if i]
            done = await undo(owner_id, memory_ids)
            await interaction.response.send_message(
                UNDONE if done else ALREADY_UNDONE, ephemeral=True
            )

    return UndoButton


OPEN = "open"
PANEL = "memory"
PAGE_SIZE = 8
"""每頁幾條：每條是 Section + 文字 + 按鈕三個元件，一則訊息最多 40 個（07 §1）。"""
PENDING_SIZE = 5
"""待確認頁一次顯示幾條：每條是文字 + 一列兩顆按鈕四個元件。處理完下一條會自動補上。"""
MAX_LINE = 80
TAIPEI = timezone(timedelta(hours=8))
CATEGORIES = {"basic": "基本資料", "preference": "偏好", "fact": "事實"}

Callback = Callable[[discord.Interaction], Coroutine[Any, Any, None]]
Decide = Callable[..., Awaitable[bool]]
"""`MemoryStore.confirm` 或 `MemoryStore.dismiss`。"""
PanelOpener = Callable[[discord.Interaction], Awaitable[None]]
"""開啟按的人自己的 `/記憶` 面板（ephemeral）。"""

OPEN_PROMPT = "🧠 記憶面板只有你看得到，按下面的按鈕開啟。"
EMPTY = "還沒有任何記憶。聊天中對你以後有用的事會自動記住，也可以對我說「記住…」。"
PENDING_HINT = "-# 這些是我從聊天中推測的，你確認後才會用到；說不對就會刪掉。"
NO_PENDING = "沒有待確認的記憶了。"
EPISODES_HINT = "-# 有計畫或產出檔案的任務完成後會留一筆回顧，之後問「上次那份報告」就找得到。"
NO_EPISODES = "沒有回顧了。"
DM_ONLY_HIDDEN = (
    "-# 🔒 只在私訊使用的記憶不會在這裡顯示；在和 bot 的私訊中開啟 `/記憶` 可以看到全部。"
)


def _line(memory: StoredMemory) -> str:
    content = discord.utils.escape_markdown(" ".join(memory.content.split()))
    if len(content) > MAX_LINE:
        content = content[: MAX_LINE - 1] + "…"
    meta = [CATEGORIES.get(memory.category, memory.category)]
    meta.append(memory.created_at.astimezone(TAIPEI).strftime("%m/%d"))
    if memory.visibility == DM_ONLY:
        meta.append("🔒 僅私訊")
    return f"・{content}\n-# {' ・ '.join(meta)}"


def _episode_line(episode: StoredEpisode) -> str:
    title = discord.utils.escape_markdown(" ".join(episode.title.split()))
    summary = discord.utils.escape_markdown(" ".join(episode.summary.split()))
    if len(summary) > MAX_LINE:
        summary = summary[: MAX_LINE - 1] + "…"
    meta = [episode.created_at.astimezone(TAIPEI).strftime("%m/%d")]
    if episode.artifacts:
        meta.append(f"📎 {len(episode.artifacts)} 個檔案")
    if episode.visibility == DM_ONLY:
        meta.append("🔒 僅私訊")
    return f"・**{title}**：{summary}\n-# {' ・ '.join(meta)}"


class MemoryPanel(ui.LayoutView):
    """按的人自己的記憶，新的在前；刪除是真的刪除（10 §6.2）。"""

    def __init__(
        self,
        store: MemoryStore,
        user_id: int,
        scope: Scope,
        episodes: EpisodeStore | None = None,
    ) -> None:
        super().__init__(timeout=panel.TIMEOUT_S)
        self._store, self._user_id = store, user_id
        self._episodes = episodes
        self._visibilities = visibilities(scope)
        self._dm = scope.bot_dm
        self._offset = 0
        self._episode_offset = 0
        self._reviewing = False
        self._recalling = False

    async def render(self) -> "MemoryPanel":
        self.clear_items()
        if self._reviewing:
            self.add_item(await self._pending_container())
            return self
        if self._recalling and self._episodes is not None:
            self.add_item(await self._episodes_container(self._episodes))
            return self
        memories, total = await self._page()
        if not memories and self._offset:
            # 刪掉了最後一頁的最後一條：回到上一頁
            self._offset = max(0, self._offset - PAGE_SIZE)
            memories, total = await self._page()
        items: list[ui.Item[MemoryPanel]] = [ui.TextDisplay(f"## 🧠 你的記憶（{total} 條）")]
        _, waiting = await self._pending(limit=0)
        tabs: list[ui.Button[MemoryPanel]] = []
        if waiting:
            review = ui.Button[MemoryPanel](
                emoji="📝",
                label=f"待確認（{waiting}）",
                custom_id=panel.encode(PANEL, "list", "review"),
            )
            review.callback = self._switch(reviewing=True)  # type: ignore[method-assign,assignment]
            tabs.append(review)
        if self._episodes is not None:
            _, past = await self._episodes.page(
                self._user_id, visibilities=self._visibilities, offset=0, limit=0
            )
            if past:
                recall = ui.Button[MemoryPanel](
                    emoji="📜",
                    label=f"回顧（{past}）",
                    custom_id=panel.encode(PANEL, "list", "episodes"),
                )
                recall.callback = self._switch(recalling=True)  # type: ignore[method-assign,assignment]
                tabs.append(recall)
        if tabs:
            items.append(ui.ActionRow(*tabs))
        for memory in memories:
            delete = ui.Button[MemoryPanel](
                emoji="🗑", custom_id=panel.encode(PANEL, "list", f"del{memory.id}")
            )
            delete.callback = self._deleter(memory.id)  # type: ignore[method-assign,assignment]
            items.append(ui.Section(ui.TextDisplay(_line(memory)), accessory=delete))
        if not memories:
            items.append(ui.TextDisplay(EMPTY))
        if not self._dm:
            items.append(ui.TextDisplay(DM_ONLY_HIDDEN))
        if total > PAGE_SIZE:
            items.append(ui.ActionRow(*self._nav(total, self._offset, "list")))
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))
        return self

    async def _pending_container(self) -> ui.Container["MemoryPanel"]:
        memories, total = await self._pending(limit=PENDING_SIZE)
        items: list[ui.Item[MemoryPanel]] = [
            ui.TextDisplay(f"## 📝 待確認（{total} 條）"),
            ui.TextDisplay(PENDING_HINT if memories else NO_PENDING),
        ]
        for memory in memories:
            confirm = ui.Button[MemoryPanel](
                style=discord.ButtonStyle.success,
                emoji="✅",
                label="對",
                custom_id=panel.encode(PANEL, "pending", f"ok{memory.id}"),
            )
            dismiss = ui.Button[MemoryPanel](
                emoji="🗑", label="不對", custom_id=panel.encode(PANEL, "pending", f"no{memory.id}")
            )
            confirm.callback = self._decider(self._store.confirm, memory.id)  # type: ignore[method-assign,assignment]
            dismiss.callback = self._decider(self._store.dismiss, memory.id)  # type: ignore[method-assign,assignment]
            items += [ui.TextDisplay(_line(memory)), ui.ActionRow(confirm, dismiss)]
        back = ui.Button[MemoryPanel](
            emoji="◀", label="返回記憶", custom_id=panel.encode(PANEL, "pending", "back")
        )
        back.callback = self._switch(reviewing=False)  # type: ignore[method-assign,assignment]
        items.append(ui.ActionRow(back))
        return ui.Container(*items, accent_color=theme.SLATE_BLUE)

    async def _episodes_container(self, store: EpisodeStore) -> ui.Container["MemoryPanel"]:
        async def page() -> tuple[list[StoredEpisode], int]:
            return await store.page(
                self._user_id,
                visibilities=self._visibilities,
                offset=self._episode_offset,
                limit=PAGE_SIZE,
            )

        episodes, total = await page()
        if not episodes and self._episode_offset:
            self._episode_offset = max(0, self._episode_offset - PAGE_SIZE)
            episodes, total = await page()
        items: list[ui.Item[MemoryPanel]] = [
            ui.TextDisplay(f"## 📜 回顧（{total} 筆）"),
            ui.TextDisplay(EPISODES_HINT if episodes else NO_EPISODES),
        ]
        for episode in episodes:
            delete = ui.Button[MemoryPanel](
                emoji="🗑", custom_id=panel.encode(PANEL, "episodes", f"del{episode.id}")
            )
            delete.callback = self._episode_deleter(store, episode.id)  # type: ignore[method-assign,assignment]
            items.append(ui.Section(ui.TextDisplay(_episode_line(episode)), accessory=delete))
        if not self._dm:
            items.append(ui.TextDisplay(DM_ONLY_HIDDEN))
        back = ui.Button[MemoryPanel](
            emoji="◀", label="返回記憶", custom_id=panel.encode(PANEL, "episodes", "back")
        )
        back.callback = self._switch(recalling=False)  # type: ignore[method-assign,assignment]
        row: list[ui.Button[Any]] = [back]
        if total > PAGE_SIZE:
            row = [*self._nav(total, self._episode_offset, "episodes"), back]
        items.append(ui.ActionRow(*row))
        return ui.Container(*items, accent_color=theme.SLATE_BLUE)

    def _episode_deleter(self, store: EpisodeStore, episode_id: int) -> Callback:
        async def delete(interaction: discord.Interaction) -> None:
            await store.delete(self._user_id, episode_id, visibilities=self._visibilities)
            await interaction.response.edit_message(view=await self.render())

        return delete

    async def _pending(self, *, limit: int) -> tuple[list[StoredMemory], int]:
        return await self._store.pending(
            self._user_id, visibilities=self._visibilities, limit=limit
        )

    def _switch(self, *, reviewing: bool = False, recalling: bool = False) -> Callback:
        async def switch(interaction: discord.Interaction) -> None:
            self._reviewing, self._recalling = reviewing, recalling
            await interaction.response.edit_message(view=await self.render())

        return switch

    def _decider(self, decide: Decide, memory_id: int) -> Callback:
        async def apply(interaction: discord.Interaction) -> None:
            await decide(self._user_id, memory_id, visibilities=self._visibilities)
            await interaction.response.edit_message(view=await self.render())

        return apply

    async def _page(self) -> tuple[list[StoredMemory], int]:
        return await self._store.page(
            self._user_id, visibilities=self._visibilities, offset=self._offset, limit=PAGE_SIZE
        )

    def _nav(self, total: int, offset: int, page: str) -> list[ui.Button[Any]]:
        """`page` 是 `list`（記憶）或 `episodes`（回顧），各自記住在第幾頁。"""
        pages = -(-total // PAGE_SIZE)
        current = offset // PAGE_SIZE + 1
        prev = ui.Button[MemoryPanel](
            emoji="◀", custom_id=panel.encode(PANEL, page, "prev"), disabled=current == 1
        )
        label = ui.Button[MemoryPanel](
            label=f"{current} / {pages}", custom_id=panel.encode(PANEL, page, "at"), disabled=True
        )
        after = ui.Button[MemoryPanel](
            emoji="▶", custom_id=panel.encode(PANEL, page, "next"), disabled=current == pages
        )
        prev.callback = self._mover(-PAGE_SIZE, page)  # type: ignore[method-assign,assignment]
        after.callback = self._mover(PAGE_SIZE, page)  # type: ignore[method-assign,assignment]
        return [prev, label, after]

    def _mover(self, step: int, page: str) -> Callback:
        async def move(interaction: discord.Interaction) -> None:
            if page == "episodes":
                self._episode_offset = max(0, self._episode_offset + step)
            else:
                self._offset = max(0, self._offset + step)
            await interaction.response.edit_message(view=await self.render())

        return move

    def _deleter(self, memory_id: int) -> Callback:
        async def delete(interaction: discord.Interaction) -> None:
            await self._store.delete(self._user_id, memory_id, visibilities=self._visibilities)
            await interaction.response.edit_message(view=await self.render())

        return delete


def interaction_scope(interaction: discord.Interaction) -> Scope:
    # 只有 bot 私訊才看得到 `dm_only`：群組私訊、使用者之間的私訊也沒有 guild，但不算（10 §6.1）
    return Scope(
        channel_id=interaction.channel_id or 0,
        guild_id=interaction.guild_id,
        bot_dm=interaction.context.dm_channel,
    )


def make_panel_opener(store: MemoryStore, episodes: EpisodeStore | None = None) -> PanelOpener:
    async def open_panel(interaction: discord.Interaction) -> None:
        scope = interaction_scope(interaction)
        view = MemoryPanel(store, interaction.user.id, scope, episodes)
        await interaction.response.send_message(view=await view.render(), ephemeral=True)

    return open_panel


def open_custom_id() -> str:
    return ids.encode(OPEN, PANEL)


def open_prompt() -> ui.LayoutView:
    """`&記憶` 的回覆：按下去開啟按的人自己的面板（別人按到也只看到自己的）。"""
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


def make_open_button(open_panel: PanelOpener) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class OpenButton(ui.DynamicItem[ui.Button[Any]], template=_OPEN_TEMPLATE):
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
        ) -> "OpenButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired or self.parsed.session_id != PANEL:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            await open_panel(interaction)

    return OpenButton


def make_memory_command(open_panel: PanelOpener) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("memory", zh_TW="記憶"), description="查看、刪除 AI 記得的關於你的事"
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def memory(interaction: discord.Interaction) -> None:
        await open_panel(interaction)

    return memory
