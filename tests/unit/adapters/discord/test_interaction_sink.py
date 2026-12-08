"""bot 不能自己發訊息的地方：卡片寫在 interaction 回覆上，約 13 分鐘後轉私訊（D6、11 §3.4）。"""

import json
from datetime import timedelta
from unittest.mock import MagicMock

import discord
from discord import ui

from shield_ai.adapters.discord.interaction_sink import (
    DM_FAILED,
    HANDOFF_AFTER,
    HANDOFF_NOTICE,
    InteractionSink,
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
    def __init__(self) -> None:
        self.messages: list[FakeMessage] = []

    async def send(self, *, view: ui.LayoutView, wait: bool) -> FakeMessage:
        assert wait
        message = FakeMessage("followup", texts(view))
        self.messages.append(message)
        return message


class FakeInteraction:
    def __init__(self, *, closed_dm: bool = False) -> None:
        self.created_at = discord.utils.utcnow()
        self.original = ""
        self.followup = FakeFollowup()
        self.dm = FakeDM(closed=closed_dm)

        async def create_dm() -> FakeDM:
            return self.dm

        self.user = type("U", (), {"create_dm": staticmethod(create_dm)})()

    async def edit_original_response(self, *, view: ui.LayoutView) -> None:
        self.original = texts(view)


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
