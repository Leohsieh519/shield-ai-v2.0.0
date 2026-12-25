"""bot 不能自己發訊息的地方：卡片寫在 interaction 的回覆上，約 13 分鐘後轉私訊（D6、11 §3.4）。

bot 在的伺服器與私訊，卡片由 bot 自己發（D13，`ChannelSink`），沒有 15 分鐘的限制。
使用者安裝的 App 在 bot 不是成員的伺服器、群組私訊，或頻道沒有發訊息權限時，只能用
interaction 回覆，而 interaction 的回覆權限只有 15 分鐘，所以：

1. 卡片寫在 interaction 的原始回覆上，長答案的第二則以後用 followup。
2. 從 interaction 建立起約 13 分鐘時（`hand_off`），在私訊發一張新卡片接著更新，
   原卡片改成「完成後私訊交給你」。renderer 照常編輯舊的 handle，這裡轉到私訊的訊息上。
3. 使用者安裝的 App 在 bot 不在的伺服器，一個 interaction 最多 5 則 followup（Discord 文件
   Followup Messages）：要第 6 則 followup 時提前轉私訊，不讓長答案被截斷。
4. 私訊傳不出去（使用者關閉私訊）、或使用者在 `/設定` 不允許 bot 私訊（`allow_dm`）時，
   原卡片改成提示，之後的更新都略過，並呼叫 `on_stopped` 讓呼叫端停止 Agent。
"""

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

import discord
import structlog
from discord import ui

from shield_ai.adapters.discord.errors import DISCORD_ERRORS, reason
from shield_ai.adapters.discord.ui import theme

log = structlog.get_logger(__name__)

HANDOFF_AFTER = timedelta(minutes=13)
"""interaction 的回覆權限是 15 分鐘，留 2 分鐘給轉移本身。"""
HANDOFF_NOTICE = "⏳ 還在進行中，完成後會**私訊**交給你。"
DM_FAILED = "⚠️ 回答太長，需要改用私訊，但沒辦法私訊你，所以先停止了。請開啟私訊後再問一次。"
DM_DISALLOWED = (
    "⚠️ 需要改用私訊交給你，但你在 `/設定` →「通知」關閉了私訊，所以先停止了。"
    "可以在 bot 能發言的頻道再問一次。"
)
FOLLOWUP_LIMIT = 5
"""使用者安裝的 App 不在伺服器裡時，每個 interaction 的 followup 上限。"""


def may_send(channel: Any, permissions: discord.Permissions) -> bool:
    """這些權限能不能在 `channel` 發訊息。討論串（含論壇貼文）看的是另一個權限。"""
    if isinstance(channel, discord.Thread):
        return permissions.send_messages_in_threads
    return permissions.send_messages


def can_post(interaction: discord.Interaction) -> bool:
    """bot 能不能在這裡自己發訊息（D13）；不能時要用 `InteractionSink`（D6）。"""
    if interaction.guild_id is None:
        # 和 bot 的私訊可以；使用者之間的私訊、群組私訊（使用者安裝的 App）不行
        return interaction.context.dm_channel
    return interaction.is_guild_integration() and may_send(
        interaction.channel, interaction.app_permissions
    )


def with_files(files: Sequence[discord.File], *, editing: bool = False) -> dict[str, Any]:
    """送出 / 編輯訊息時上傳附件的參數。沒有檔案就不傳：編輯時傳空的 `attachments` 會刪掉
    訊息上已有的附件。"""
    if not files:
        return {}
    return {"attachments" if editing else "files": list(files)}


def notice(text: str) -> ui.LayoutView:
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(ui.TextDisplay(text), accent_color=theme.ANSWER_COLOR))
    return view


class InteractionSink:
    """`AnswerRenderer` 的 `MessageSink`。

    `original` 是已經存在的卡片訊息（按提問卡按鈕繼續回答時），沒有時第一則寫在
    interaction 的原始回覆上（呼叫端要先 `defer`）。`ephemeral` 時長答案的 followup
    也只給本人看（右鍵「摘要」「翻譯」，#290；原始回覆是否 ephemeral 由 `defer` 決定）。
    `owner_id` 是提問的人，轉私訊時傳給他；沒給時是按的人（別人按核准時兩者不同，#369）。
    """

    def __init__(
        self,
        interaction: discord.Interaction,
        *,
        original: Any = None,
        ephemeral: bool = False,
        owner_id: int | None = None,
    ) -> None:
        self._interaction = interaction
        self._owner_id = interaction.user.id if owner_id is None else owner_id
        self._ephemeral = ephemeral
        self._original: Any = original if original is not None else interaction
        self._original_used = original is not None
        self._views: dict[int, tuple[Any, ui.LayoutView]] = {}
        """`id(handle)` → `(handle, 最後的畫面)`：轉私訊時重發。"""
        self._dm: discord.abc.Messageable | None = None
        self._moved: dict[int, discord.Message] = {}
        self._followups = 0
        self.stopped = False
        self.on_stopped: Callable[[], Awaitable[None]] | None = None
        """私訊傳不出去、停止更新時呼叫（停止 Agent，不要在背景繼續花錢）。"""
        self.allow_dm = True
        """使用者在 `/設定` 允不允許 bot 私訊；不允許時不轉私訊、直接停止。"""

    @property
    def deadline(self) -> datetime:
        return self._interaction.created_at + HANDOFF_AFTER

    async def send(
        self, view: ui.LayoutView, *, files: Sequence[discord.File] = (), after: Any = None
    ) -> Any:
        # interaction 的回覆不能指定要回覆哪一則，`after` 用不到（#608）
        if self.stopped:
            return None
        # 再送 followup 會被 Discord 拒絕，答案停在一半：提前轉私訊
        if self._dm is None and self._followups_full() and not await self.hand_off():
            return None
        if self._dm is not None:
            return await self._dm.send(view=view, **with_files(files))
        handle: Any
        if not self._original_used:
            self._original_used = True
            await self._interaction.edit_original_response(
                view=view, **with_files(files, editing=True)
            )
            handle = self._original
        else:
            handle = await self._interaction.followup.send(
                view=view, wait=True, **self._private(), **with_files(files)
            )
            self._followups += 1
        self._views[id(handle)] = (handle, view)
        return handle

    def _private(self) -> dict[str, Any]:
        return {"ephemeral": True} if self._ephemeral else {}

    def _followups_full(self) -> bool:
        return self._followups >= FOLLOWUP_LIMIT and not self._interaction.is_guild_integration()

    async def edit(
        self, handle: Any, view: ui.LayoutView, *, files: Sequence[discord.File] = ()
    ) -> None:
        if self.stopped or handle is None:
            return
        if self._dm is not None:
            await self._moved.get(id(handle), handle).edit(
                view=view, **with_files(files, editing=True)
            )
            return
        self._views[id(handle)] = (handle, view)
        await self._edit_here(handle, view, files)

    async def _edit_here(
        self, handle: Any, view: ui.LayoutView, files: Sequence[discord.File] = ()
    ) -> None:
        if handle is self._original:
            await self._interaction.edit_original_response(
                view=view, **with_files(files, editing=True)
            )
        else:
            await handle.edit(view=view, **with_files(files, editing=True))

    async def hand_off(self) -> bool:
        """轉到私訊；私訊傳不出去時回傳 False（之後的更新都略過）。

        要和 renderer 的更新錯開：在 renderer 的鎖裡呼叫（`AnswerRenderer.locked`；
        `send` 本身就在 renderer 的鎖裡）。
        """
        if self._dm is not None or self.stopped:
            return not self.stopped
        if not self.allow_dm:
            await self._stop(DM_DISALLOWED)
            return False
        try:
            dm = await self._interaction.client.create_dm(discord.Object(self._owner_id))
            moved = {key: await dm.send(view=view) for key, (_, view) in self._views.items()}
        except discord.HTTPException as exc:
            log.warning("轉私訊失敗", status=exc.status)
            await self._stop(DM_FAILED)
            return False
        self._dm, self._moved = dm, moved
        await self._try_notice(HANDOFF_NOTICE)
        return True

    async def _stop(self, text: str) -> None:
        self.stopped = True
        await self._try_notice(text)
        if self.on_stopped is not None:
            await self.on_stopped()

    async def _try_notice(self, text: str) -> None:
        # 原卡片只剩提示；長答案的其他幾則清成同樣的提示，避免停在一半的內容
        for handle, _ in self._views.values() or [(self._original, None)]:
            try:
                await self._edit_here(handle, notice(text))
            except DISCORD_ERRORS as exc:
                log.warning("更新原卡片失敗", status=reason(exc))
