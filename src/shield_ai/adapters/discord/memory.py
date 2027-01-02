"""記憶的 Discord 元件（#137）。

- 回答卡「🧠 已記住」旁的「↩️ 復原」（10 §4.1）：`custom_id` 的 session 欄位放提問者、
  參數放記憶編號，只有提問者本人能復原。
<<<<<<< HEAD
- 回答卡「🧠 參考的記憶」（#734）：列出這次回答前帶入的記憶，可以直接修改或刪除。卡片上只有編號，
  內容按了才讀，只給提問者本人看。
=======
>>>>>>> origin/main
- `/記憶` 面板（10 §6.2）：檢視、新增、修改、釘選、刪除自己的記憶，ephemeral。公開頻道不顯示
  `dm_only` 的記憶。一條的操作在它自己的頁面（按「✏️」），列表一列只放得下一顆按鈕（#734）。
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

from shield_ai.adapters.discord.ui import ids, open_private, panel, theme
from shield_ai.adapters.discord.ui.open_private import PanelOpener
from shield_ai.agent.inbound import Scope
from shield_ai.memory.episodes import EpisodeStore, StoredEpisode
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore, writes_memory
from shield_ai.memory.retrieval import visibilities
from shield_ai.memory.store import (
    ANYWHERE,
    DM_ONLY,
    MAX_FACTS,
    MAX_PINNED,
    MemoryFull,
    MemoryStore,
    StoredMemory,
)
from shield_ai.tools.builtin.memory import MAX_CONTENT

UNDO = "undo"
USED = "memories"

UndoHandler = Callable[[int, Sequence[int]], Awaitable[int]]
"""`(user_id, 記憶編號)` → 刪掉本人的這些記憶（`MemoryStore.undo`），回傳實際復原的條數。"""

UNDONE = "↩️ 已復原，不會記住這件事。"
ALREADY_UNDONE = "已經復原過了。"


def _with_ids(action: str, owner_id: int, memory_ids: Sequence[int]) -> str:
    """放不下的編號（超過 `custom_id` 長度上限）不放：一回合記住那麼多件事的情況很少見。"""
    room = ids.MAX_LENGTH - len(ids.encode(action, str(owner_id)))
    param = ""
    for memory_id in memory_ids:
        longer = f"{param}-{memory_id}" if param else str(memory_id)
        if len(longer) > room:
            break
        param = longer
    return ids.encode(action, str(owner_id), param)


def undo_custom_id(owner_id: int, memory_ids: Sequence[int]) -> str:
    return _with_ids(UNDO, owner_id, memory_ids)


def memories_custom_id(owner_id: int, memory_ids: Sequence[int]) -> str:
    """倒過來放：每次都帶入的（釘選、基本資料）排在最前面，放不下時先省略它們。"""
    return _with_ids(USED, owner_id, memory_ids[::-1])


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


UsedOpener = Callable[[discord.Interaction, Sequence[int]], Awaitable[None]]
"""`(interaction, 記憶編號)` → 用 ephemeral 面板列出這幾條。"""
_USED_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(USED))


def used_not_owner(owner_id: int) -> str:
    return f"只有提問的 <@{owner_id}> 可以看參考了哪些記憶。"


def make_used_button(open_used: UsedOpener) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class UsedButton(ui.DynamicItem[ui.Button[Any]], template=_USED_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(
                ui.Button(
                    label=theme.MEMORIES_LABEL, emoji=theme.MEMORIES_EMOJI, custom_id=custom_id
                )
            )
            parsed = ids.decode(custom_id)
            # template 已保證格式正確
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "UsedButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            owner_id = int(self.parsed.session_id)
            if interaction.user.id != owner_id:
                await interaction.response.send_message(used_not_owner(owner_id), ephemeral=True)
                return
            await open_used(interaction, [int(i) for i in self.parsed.param.split("-") if i])

    return UsedButton


OPEN = "open"
PANEL = "memory"
PAGE_SIZE = 8
"""每頁幾條：每條是 Section + 文字 + 按鈕三個元件，一則訊息最多 40 個（07 §1）。"""
USED_SIZE = 11
"""「這次參考的記憶」最多列幾條：沒有分頁，一則訊息最多放得下這麼多。"""
PENDING_SIZE = 5
"""待確認頁一次顯示幾條：每條是文字 + 一列兩顆按鈕四個元件。處理完下一條會自動補上。"""
MAX_LINE = 80
TAIPEI = timezone(timedelta(hours=8))
CATEGORIES = {"basic": "基本資料", "preference": "偏好", "fact": "事實"}

Callback = Callable[[discord.Interaction], Coroutine[Any, Any, None]]
Decide = Callable[..., Awaitable[bool]]
"""`MemoryStore.confirm` 或 `MemoryStore.dismiss`。"""
Check = Callable[[discord.Interaction, str], Awaitable[str | None]]
"""寫入前的檢查（記憶開關、無痕、內容審查）：可以存時是 None，否則是給使用者看的原因。"""

OPEN_PROMPT = "🧠 記憶面板只有你看得到，按下面的按鈕開啟。"
EMPTY = "還沒有任何記憶。聊天中對你以後有用的事會自動記住，也可以對我說「記住…」。"
PENDING_HINT = "-# 這些是我從聊天中推測的，你確認後才會用到；說不對就會刪掉。"
NO_PENDING = "沒有待確認的記憶了。"
EPISODES_HINT = "-# 有計畫或產出檔案的任務完成後會留一筆回顧，之後問「上次那份報告」就找得到。"
NO_EPISODES = "沒有回顧了。"
DM_ONLY_HIDDEN = (
    "-# 🔒 只在私訊使用的記憶不會在這裡顯示；在和 bot 的私訊中開啟 `/記憶` 可以看到全部。"
)
VISIBILITIES = {ANYWHERE: "任何地方都可以用", DM_ONLY: "🔒 只在私訊使用（健康、財務等私人的事）"}
PIN_HINT = f"-# 釘選的記憶每次回答都會參考，最多 {MAX_PINNED} 條。"
CHECKING = "⏳ 正在檢查內容…"
SAVED = "✅ 已儲存。"
SAVED_HIDDEN = "✅ 已儲存。只在私訊使用，所以不會在這裡顯示。"
GONE = "這條記憶已經不在了。"
<<<<<<< HEAD
USED_HINT = "-# 回答前先帶給我參考的，不一定每條都用到。記錯或不想用的，按「✏️」修改或刪除。"
USED_MORE = "-# 其餘每次都會參考的（釘選、基本資料）在「全部記憶」。"
USED_GONE = "這次參考的記憶都已經刪除，或改成只在私訊使用。"
=======
>>>>>>> origin/main
EMPTY_CONTENT = "內容不能是空白的。"
FULL = f"記憶已達上限 {MAX_FACTS} 條，請先刪除一些不需要的。"
PINS_FULL = f"最多釘選 {MAX_PINNED} 條（包含只在私訊使用的），請先取消其他的。"
INCOGNITO = "現在是無痕模式，不會寫入記憶。先用 `/無痕` 關閉再試。"
MEMORY_OFF = "你在 `/設定` 關閉了記憶，或選擇不保存對話，所以不會寫入記憶。"


def make_check(profiles: ProfileStore, incognito: Incognito, screen: Check) -> Check:
    """自己寫的記憶和「記住…」守一樣的規則，另外經過內容審查（`screen`）：之後會一直帶入。"""

    async def check(interaction: discord.Interaction, content: str) -> str | None:
        user_id = interaction.user.id
        if user_id in incognito:
            return INCOGNITO
        if not writes_memory(await profiles.get(user_id)):
            return MEMORY_OFF
        return await screen(interaction, content)

    return check


def _line(memory: StoredMemory, max_chars: int = MAX_LINE) -> str:
    content = discord.utils.escape_markdown(" ".join(memory.content.split()))
    if len(content) > max_chars:
        content = content[: max_chars - 1] + "…"
    meta = [CATEGORIES.get(memory.category, memory.category)]
    if memory.pinned:
        meta.insert(0, "📌 釘選")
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
        check: Check | None = None,
<<<<<<< HEAD
        used: Sequence[int] = (),
    ) -> None:
        """`check` 是 None 時不能新增與修改（沒有檢查就不寫入）。

        `used` 有值時先只列出這幾條（回答卡的「🧠 參考的記憶」），可以切到全部。"""
        super().__init__(timeout=panel.TIMEOUT_S)
        self._store, self._user_id = store, user_id
        self._check = check
        self._used = tuple(used)
=======
    ) -> None:
        """`check` 是 None 時不能新增與修改（沒有檢查就不寫入）。"""
        super().__init__(timeout=panel.TIMEOUT_S)
        self._store, self._user_id = store, user_id
        self._check = check
>>>>>>> origin/main
        self._opened: int | None = None
        """正在看哪一條；None 是列表。"""
        self._notice = ""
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
        if self._opened is not None:
            memory = await self._store.get(
                self._user_id, self._opened, visibilities=self._visibilities
            )
            if memory is not None:
                self.add_item(self._detail_container(memory))
                return self
            # 從別的地方刪掉了，或剛改成只在私訊使用
            self._opened = None
            self._notice = self._notice or GONE
<<<<<<< HEAD
        if self._used:
            self.add_item(await self._used_container())
            return self
=======
>>>>>>> origin/main
        memories, total = await self._page()
        if not memories and self._offset:
            # 刪掉了最後一頁的最後一條：回到上一頁
            self._offset = max(0, self._offset - PAGE_SIZE)
            memories, total = await self._page()
        items: list[ui.Item[MemoryPanel]] = [
            ui.TextDisplay(f"## 🧠 你的記憶（{total} 條）{self._take_notice()}")
        ]
        _, waiting = await self._pending(limit=0)
        tabs: list[ui.Button[MemoryPanel]] = []
        if self._check is not None:
            add = ui.Button[MemoryPanel](
                emoji="➕", label="新增", custom_id=panel.encode(PANEL, "list", "add")
            )
            add.callback = self._form(None)  # type: ignore[method-assign,assignment]
            tabs.append(add)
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
<<<<<<< HEAD
            items.append(self._row(memory, "list"))
=======
            opener = ui.Button[MemoryPanel](
                emoji="✏️", custom_id=panel.encode(PANEL, "list", f"open{memory.id}")
            )
            opener.callback = self._open(memory.id)  # type: ignore[method-assign,assignment]
            items.append(ui.Section(ui.TextDisplay(_line(memory)), accessory=opener))
>>>>>>> origin/main
        if not memories:
            items.append(ui.TextDisplay(EMPTY))
        if not self._dm:
            items.append(ui.TextDisplay(DM_ONLY_HIDDEN))
        if total > PAGE_SIZE:
            items.append(ui.ActionRow(*self._nav(total, self._offset, "list")))
        self.add_item(ui.Container(*items, accent_color=theme.SLATE_BLUE))
        return self

<<<<<<< HEAD
    def _row(self, memory: StoredMemory, page: str) -> ui.Section["MemoryPanel"]:
        opener = ui.Button[MemoryPanel](
            emoji="✏️", custom_id=panel.encode(PANEL, page, f"open{memory.id}")
        )
        opener.callback = self._open(memory.id)  # type: ignore[method-assign,assignment]
        return ui.Section(ui.TextDisplay(_line(memory)), accessory=opener)

    async def _used_container(self) -> ui.Container["MemoryPanel"]:
        """這次回答參考的記憶；已經刪掉的、在這裡看不到的不列。"""
        found = [
            await self._store.get(self._user_id, i, visibilities=self._visibilities)
            for i in self._used[:USED_SIZE]
        ]
        rows = [self._row(m, "used") for m in found if m is not None]
        everything = ui.Button[MemoryPanel](
            emoji="🧠", label="全部記憶", custom_id=panel.encode(PANEL, "used", "all")
        )
        everything.callback = self._show_all  # type: ignore[method-assign]
        return ui.Container(
            ui.TextDisplay(f"## 🧠 這次參考的記憶（{len(rows)} 條）{self._take_notice()}"),
            ui.TextDisplay(USED_HINT if rows else USED_GONE),
            *rows,
            *([ui.TextDisplay(USED_MORE)] if len(self._used) > USED_SIZE else []),
            ui.ActionRow(everything),
            accent_color=theme.SLATE_BLUE,
        )

    async def _show_all(self, interaction: discord.Interaction) -> None:
        self._used = ()
        await interaction.response.edit_message(view=await self.render())

=======
>>>>>>> origin/main
    def _take_notice(self) -> str:
        """上一個動作的結果，只顯示一次。"""
        notice, self._notice = self._notice, ""
        return f"\n{notice}" if notice else ""

    def _detail_container(self, memory: StoredMemory) -> ui.Container["MemoryPanel"]:
        """一條記憶的完整內容與操作。"""
        row: list[ui.Button[MemoryPanel]] = []
        if self._check is not None:
            edit = ui.Button[MemoryPanel](
                emoji="✏️", label="修改", custom_id=panel.encode(PANEL, "detail", "edit")
            )
            edit.callback = self._form(memory)  # type: ignore[method-assign,assignment]
            row.append(edit)
        pin = ui.Button[MemoryPanel](
            emoji="📌",
            label="取消釘選" if memory.pinned else "釘選",
            custom_id=panel.encode(PANEL, "detail", "pin"),
        )
        pin.callback = self._pinner(memory)  # type: ignore[method-assign,assignment]
        delete = ui.Button[MemoryPanel](
            style=discord.ButtonStyle.danger,
            emoji="🗑",
            label="刪除",
            custom_id=panel.encode(PANEL, "detail", "del"),
        )
        delete.callback = self._deleter(memory.id)  # type: ignore[method-assign,assignment]
        back = ui.Button[MemoryPanel](
            emoji="◀", label="返回記憶", custom_id=panel.encode(PANEL, "detail", "back")
        )
        back.callback = self._open(None)  # type: ignore[method-assign,assignment]
        return ui.Container(
            ui.TextDisplay(f"## 🧠 這條記憶{self._take_notice()}"),
            # 跳脫 Markdown 後可能變長，留兩倍就一定放得下完整內容
            ui.TextDisplay(_line(memory, MAX_CONTENT * 2)),
            ui.TextDisplay(PIN_HINT),
            ui.ActionRow(*row, pin, delete, back),
            accent_color=theme.SLATE_BLUE,
        )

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

    def _open(self, memory_id: int | None) -> Callback:
        async def show(interaction: discord.Interaction) -> None:
            self._opened = memory_id
            await interaction.response.edit_message(view=await self.render())

        return show

    def _deleter(self, memory_id: int) -> Callback:
        async def delete(interaction: discord.Interaction) -> None:
            done = await self._store.delete(
                self._user_id, memory_id, visibilities=self._visibilities
            )
            self._opened = None
            self._notice = "🗑 已刪除。" if done else GONE
            await interaction.response.edit_message(view=await self.render())

        return delete

    def _pinner(self, memory: StoredMemory) -> Callback:
        async def pin(interaction: discord.Interaction) -> None:
            try:
                await self._store.pin(
                    self._user_id, memory.id, not memory.pinned, visibilities=self._visibilities
                )
            except MemoryFull:
                self._notice = PINS_FULL
            await interaction.response.edit_message(view=await self.render())

        return pin

    def _form(self, memory: StoredMemory | None) -> Callback:
        async def show(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(MemoryModal(self, memory))

        return show

    async def submit(
        self,
        interaction: discord.Interaction,
        memory_id: int | None,
        content: str,
        category: str,
        visibility: str,
    ) -> None:
        """新增（`memory_id` 是 None）或修改；檢查沒通過就不存。"""
        assert self._check is not None  # 有檢查才有開表單的按鈕
        content = " ".join(content.split())
        # 審查鏈換備援時可能超過 Discord 的 3 秒回應期限：先回應
        self._notice = CHECKING
        await interaction.response.edit_message(view=await self.render())
        self._notice = (
            await self._check(interaction, content) if content else EMPTY_CONTENT
        ) or await self._save(memory_id, content, category, visibility)
        await interaction.edit_original_response(view=await self.render())

    async def _save(
        self, memory_id: int | None, content: str, category: str, visibility: str
    ) -> str:
        """存起來，回傳要顯示的結果。"""
        if memory_id is None:
            try:
                await self._store.add(
                    self._user_id, content, category=category, visibility=visibility
                )
            except MemoryFull:
                return FULL
            self._offset = 0
        elif not await self._store.edit(
            self._user_id,
            memory_id,
            content,
            category=category,
            visibility=visibility,
            visibilities=self._visibilities,
        ):
            return GONE
        return SAVED if visibility in self._visibilities else SAVED_HIDDEN


class MemoryModal(ui.Modal):
    def __init__(self, opened: MemoryPanel, memory: StoredMemory | None) -> None:
        super().__init__(title="新增記憶" if memory is None else "修改記憶")
        self._panel, self._id = opened, None if memory is None else memory.id
        self.content: ui.TextInput[Any] = ui.TextInput(
            label="要記住什麼",
            style=discord.TextStyle.paragraph,
            placeholder="例如：不吃辣，喜歡日式料理",
            default=None if memory is None else memory.content,
            max_length=MAX_CONTENT,
        )
        self.category = _choices(CATEGORIES, "preference" if memory is None else memory.category)
        self.visibility = _choices(VISIBILITIES, ANYWHERE if memory is None else memory.visibility)
        self.add_item(self.content)
        self.add_item(ui.Label(text="分類", component=self.category))
        self.add_item(ui.Label(text="在哪裡可以用", component=self.visibility))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._panel.submit(
            interaction,
            self._id,
            self.content.value,
            self.category.values[0],
            self.visibility.values[0],
        )


def _choices(labels: dict[str, str], current: str) -> ui.Select[Any]:
    return ui.Select(
        options=[
            discord.SelectOption(label=label, value=value, default=value == current)
            for value, label in labels.items()
        ]
    )


def interaction_scope(interaction: discord.Interaction) -> Scope:
    # 只有 bot 私訊才看得到 `dm_only`：群組私訊、使用者之間的私訊也沒有 guild，但不算（10 §6.1）
    return Scope(
        channel_id=interaction.channel_id or 0,
        guild_id=interaction.guild_id,
        bot_dm=interaction.context.dm_channel,
    )


def make_panel_opener(
    store: MemoryStore, episodes: EpisodeStore | None = None, check: Check | None = None
) -> PanelOpener:
    async def open_panel(interaction: discord.Interaction) -> None:
        scope = interaction_scope(interaction)
        view = MemoryPanel(store, interaction.user.id, scope, episodes, check)
        await interaction.response.send_message(view=await view.render(), ephemeral=True)

    return open_panel


def make_used_opener(
    store: MemoryStore, episodes: EpisodeStore | None = None, check: Check | None = None
) -> UsedOpener:
    async def open_used(interaction: discord.Interaction, used: Sequence[int]) -> None:
        scope = interaction_scope(interaction)
        view = MemoryPanel(store, interaction.user.id, scope, episodes, check, used)
        await interaction.response.send_message(view=await view.render(), ephemeral=True)

    return open_used


def open_custom_id() -> str:
    return ids.encode(OPEN, PANEL)


def open_prompt() -> ui.LayoutView:
    """`&記憶` 的回覆。"""
    return open_private.open_prompt(open_custom_id(), OPEN_PROMPT)


def make_open_button(open_panel: PanelOpener) -> type[ui.DynamicItem[ui.Button[Any]]]:
    return open_private.make_open_button(OPEN, PANEL, open_panel)


def make_memory_command(open_panel: PanelOpener) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("memory", zh_TW="記憶"), description="查看、新增、修改 AI 記得的關於你的事"
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def memory(interaction: discord.Interaction) -> None:
        await open_panel(interaction)

    return memory
