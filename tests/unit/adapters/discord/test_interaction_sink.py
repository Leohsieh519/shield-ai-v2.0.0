"""bot 不能自己發訊息的地方：卡片寫在 interaction 回覆上，約 13 分鐘後轉私訊（D6、11 §3.4）。"""

import io
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import discord
from discord import ui

from shield_ai.adapters.discord.interaction_sink import (
    DM_DISALLOWED,
    DM_FAILED,
    FOLLOWUP_LIMIT,
    HANDOFF_AFTER,
    HANDOFF_NOTICE,
    InteractionSink,
    with_files,
)


def view(text: str) -> ui.LayoutView:
    v = ui.LayoutView()
    v.add_item(ui.TextDisplay(text))
    return v


def texts(v: ui.LayoutView) -> str:
    return json.dumps(v.to_components(), ensure_ascii=False)  # type: ignore[no-untyped-call]


class FakeMessage:
    def __init__(self, where: str, shown: str) -> None:
        self.where = where
        self.shown = shown

    async def edit(self, *, view: ui.LayoutView) -> None:
        self.shown = texts(view)


class FakeDM:
    def __init__(self, *, closed: bool = False) -> None:
        self.closed = closed
        self.messages: list[FakeMessage] = []

    async def send(self, *, view: ui.LayoutView) -> FakeMessage:
        if self.closed:
            raise discord.Forbidden(MagicMock(status=403, reason="x"), "Cannot send messages")
        message = FakeMessage("dm", texts(view))
        self.messages.append(message)
        return message


class FakeFollowup:
    def __init__(self, *, limit: int | None = None) -> None:
        self.messages: list[FakeMessage] = []
        self.limit = limit

    async def send(self, *, view: ui.LayoutView, wait: bool, **files: Any) -> FakeMessage:
        assert wait
        self.files = files
        if self.limit is not None and len(self.messages) >= self.limit:
            # Discord：bot 不在的伺服器，使用者安裝的 App 最多 5 則 followup
            raise discord.HTTPException(MagicMock(status=400, reason="x"), "Max followups")
        message = FakeMessage("followup", texts(view))
        self.messages.append(message)
        return message


class FakeInteraction:
    def __init__(self, *, closed_dm: bool = False, guild_install: bool = True) -> None:
        self.created_at = discord.utils.utcnow()
        self.original = ""
        self.guild_install = guild_install
        self.followup = FakeFollowup(limit=None if guild_install else FOLLOWUP_LIMIT)
        self.dm = FakeDM(closed=closed_dm)

        async def create_dm(user: discord.abc.Snowflake) -> FakeDM:
            self.dm_to = user.id
            return self.dm

        self.user = discord.Object(7)
        self.client = SimpleNamespace(create_dm=create_dm)

    def is_guild_integration(self) -> bool:
        return self.guild_install

    async def edit_original_response(self, *, view: ui.LayoutView, **files: Any) -> None:
        self.original = texts(view)
        self.original_files = files


async def test_first_message_is_the_interaction_reply_then_followups() -> None:
    interaction = FakeInteraction()
    sink = InteractionSink(interaction)  # type: ignore[arg-type]
    first = await sink.send(view("第一段"))
    second = await sink.send(view("第二段"))
    await sink.edit(first, view("第一段（更新）"))
    assert "第一段（更新）" in interaction.original
    assert second is interaction.followup.messages[0] and "第二段" in second.shown
    assert (
        sink.deadline
        == interaction.created_at + HANDOFF_AFTER
        == interaction.created_at + timedelta(minutes=13)
    )


async def test_hand_off_moves_card_to_dm() -> None:
    interaction = FakeInteraction()
    sink = InteractionSink(interaction)  # type: ignore[arg-type]
    first = await sink.send(view("回答到一半"))
    assert await sink.hand_off()
    (moved,) = interaction.dm.messages
    assert "回答到一半" in moved.shown
    assert HANDOFF_NOTICE in interaction.original
    # renderer 照常編輯舊的 handle，實際改的是私訊那張
    await sink.edit(first, view("最終答案"))
    assert "最終答案" in moved.shown and "最終答案" not in interaction.original
    extra = await sink.send(view("第二段"))
    assert extra is interaction.dm.messages[1]
    assert await sink.hand_off()  # 已經轉過：不重複


async def test_dm_closed_stops_updates() -> None:
    interaction = FakeInteraction(closed_dm=True)
    sink = InteractionSink(interaction)  # type: ignore[arg-type]
    first = await sink.send(view("回答到一半"))
    assert not await sink.hand_off()
    assert sink.stopped and DM_FAILED.split("，")[0] in interaction.original
    await sink.edit(first, view("最終答案"))
    assert "最終答案" not in interaction.original
    assert await sink.send(view("x")) is None


async def test_existing_card_is_edited_through_interaction() -> None:
    # 按提問卡按鈕後繼續回答：卡片是按鈕所在的訊息
    interaction = FakeInteraction()
    card = FakeMessage("card", "")
    sink = InteractionSink(interaction, original=card)  # type: ignore[arg-type]
    await sink.edit(card, view("繼續"))
    assert "繼續" in interaction.original and card.shown == ""
    second = await sink.send(view("第二段"))
    assert second is interaction.followup.messages[0]


async def test_user_install_moves_to_dm_before_running_out_of_followups() -> None:
    """bot 不在的伺服器只有 5 則 followup：第 7 段開始改私訊，答案不會停在第 6 段。"""
    interaction = FakeInteraction(guild_install=False)
    sink = InteractionSink(interaction)  # type: ignore[arg-type]
    handles = [await sink.send(view(f"第{i}段")) for i in range(1, 9)]
    assert len(interaction.followup.messages) == FOLLOWUP_LIMIT
    assert [m.shown for m in interaction.dm.messages[-2:]] == [
        texts(view("第7段")),
        texts(view("第8段")),
    ]
    assert all(h is not None for h in handles)
    assert "私訊" in interaction.original
    # 前 6 段也搬到私訊，之後的編輯照樣更新
    await sink.edit(handles[0], view("第1段（更新）"))
    assert texts(view("第1段（更新）")) in [m.shown for m in interaction.dm.messages]


async def test_guild_install_has_no_followup_limit() -> None:
    interaction = FakeInteraction()
    sink = InteractionSink(interaction)  # type: ignore[arg-type]
    for i in range(1, 9):
        await sink.send(view(f"第{i}段"))
    assert len(interaction.followup.messages) == 7
    assert interaction.dm.messages == []


async def test_out_of_followups_with_closed_dm_stops() -> None:
    interaction = FakeInteraction(guild_install=False, closed_dm=True)
    sink = InteractionSink(interaction)  # type: ignore[arg-type]
    stopped: list[bool] = []

    async def on_stopped() -> None:
        stopped.append(True)

    sink.on_stopped = on_stopped
    for i in range(1, 7):
        await sink.send(view(f"第{i}段"))
    assert await sink.send(view("第7段")) is None
    assert sink.stopped and stopped == [True]
    assert "私訊" in interaction.original


def test_with_files_passes_nothing_without_files() -> None:
    # 編輯時傳空的 attachments 會刪掉訊息上已有的附件
    assert with_files([]) == {} and with_files([], editing=True) == {}
    f = discord.File(io.BytesIO(b"x"), filename="a.txt")
    assert with_files([f]) == {"files": [f]}
    assert with_files([f], editing=True) == {"attachments": [f]}


async def test_files_are_uploaded_with_the_card() -> None:
    interaction = FakeInteraction()
    sink = InteractionSink(interaction)  # type: ignore[arg-type]
    first = await sink.send(view("第一段"))
    assert interaction.original_files == {}
    f = discord.File(io.BytesIO(b"x"), filename="a.txt")
    await sink.edit(first, view("完成"), files=[f])
    assert interaction.original_files == {"attachments": [f]}
    await sink.send(view("第二段"), files=[f])
    assert interaction.followup.files == {"files": [f]}


async def test_dm_disallowed_in_settings_stops_without_dm() -> None:
    interaction = FakeInteraction()
    sink = InteractionSink(interaction)  # type: ignore[arg-type]
    stopped: list[bool] = []

    async def on_stopped() -> None:
        stopped.append(True)

    sink.on_stopped = on_stopped
    sink.allow_dm = False
    await sink.send(view("回答到一半"))
    assert not await sink.hand_off()
    assert interaction.dm.messages == [] and stopped == [True]
    assert sink.stopped and "/設定" in interaction.original
    assert DM_DISALLOWED.split("，")[0] in interaction.original


async def test_dm_goes_to_the_owner_not_the_presser() -> None:
    # 別人按核准：轉私訊要傳給提問的人（#369）
    interaction = FakeInteraction()
    await InteractionSink(interaction, original="card").hand_off()  # type: ignore[arg-type]
    assert interaction.dm_to == 7
    await InteractionSink(interaction, original="card", owner_id=1).hand_off()  # type: ignore[arg-type]
    assert interaction.dm_to == 1
