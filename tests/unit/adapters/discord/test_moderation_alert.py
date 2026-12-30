"""有新的待審內容時私訊創造者（#598）：合併、按鈕、權限、處理完換下一筆。"""

import asyncio
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import ui
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from shield_ai.adapters.discord.admin import IMAGE_GONE, NEEDS_VIEW, RESOLVED_ELSEWHERE
from shield_ai.adapters.discord.moderation_alert import (
    ALL_DONE,
    DENIED,
    ModerationAlerts,
    alert_card,
    make_alert_button,
)
from shield_ai.adapters.discord.ui import theme
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.control.access import AccessControl
from shield_ai.control.moderation import ViolationRecorder
from shield_ai.safety.moderation.categories import Action, Category
from shield_ai.safety.moderation.moderator import Verdict
from shield_ai.safety.moderation.violations import ModerationEvent
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import AuditRepo
from shield_ai.storage.blocked_images import BlockedImages
from shield_ai.storage.moderation import ModerationRepo

CREATOR, OTHER_DEV, USER = 7, 8, 3
KEY = os.urandom(32)
SECRET = "不能出現在通知裡的原文"


def text_of(view: Any) -> str:
    return "\n".join(c.content for c in view.walk_children() if hasattr(c, "content"))


class Dm:
    """創造者收到的私訊：傳了幾則、最後改成什麼。"""

    def __init__(self) -> None:
        self.cards: list[Any] = []
        self.messages: list[Any] = []
        self.refused = False

    async def send(self, view: Any) -> Any:
        if self.refused:
            return None
        self.cards.append(view)
        message = MagicMock(id=len(self.cards), edit=AsyncMock())
        self.messages.append(message)
        return message


class World:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.now = datetime(2026, 12, 11, 4, tzinfo=UTC)
        self.repo = ModerationRepo(sessions, master_key=KEY)
        self.access = AccessControl(
            AccessRepo(sessions), owner_ids=[CREATOR, OTHER_DEV], clock=lambda: self.now
        )
        self.recorder = ViolationRecorder(
            self.repo, hash_key=KEY, role=self.access.role, clock=lambda: self.now
        )
        self.dm = Dm()
        home = SimpleNamespace(access=self.access, moderation=self.repo, violations=self.recorder)
        self.alerts = ModerationAlerts(home, CREATOR, self.dm.send)  # type: ignore[arg-type]
        self.recorder.on_pending = self.alerts.schedule
        self.audit = AuditRepo(sessions)

    async def block(
        self,
        content: str = SECRET,
        *,
        action: Action = Action.BLOCK,
        category: Category = Category.HATE,
    ) -> None:
        verdict = Verdict(action, frozenset({category}), "stub")
        await self.recorder.record(ModerationEvent(USER, 10, 20, "s1", "input", verdict, content))
        await asyncio.gather(*self.alerts._running)

    async def press(self, event_id: int, action: str, *, user: int = CREATOR, on: int = 1) -> Any:
        button_cls = make_alert_button(self.alerts)
        template = button_cls.__discord_ui_compiled_template__  # type: ignore[attr-defined]
        match = re.fullmatch(template, f"sa:1:mod:{event_id}:{action}")
        assert match is not None
        button = await button_cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
        interaction = MagicMock()
        interaction.user.id, interaction.message.id = user, on
        interaction.response = MagicMock(send_message=AsyncMock(), defer=AsyncMock())
        interaction.edit_original_response = AsyncMock()
        interaction.followup.send = AsyncMock()
        interaction.client.is_owner = AsyncMock(return_value=False)
        self.told = AsyncMock()
        interaction.client.fetch_user = AsyncMock(return_value=MagicMock(send=self.told))
        await button.callback(interaction)
        return interaction


@pytest.fixture
def world(db_sessions: async_sessionmaker[AsyncSession]) -> World:
    return World(db_sessions)


async def test_blocked_content_alerts_without_the_text(world: World) -> None:
    await world.block("粗話", action=Action.WARN)
    assert world.dm.cards == []  # 警告只記錄，不通知
    await world.block()
    [card] = world.dm.cards
    text = text_of(card)
    assert "共 **1** 筆待處理，這是 `#2`" in text and "<@3> `3` · 地方：<#20>" in text
    assert "2026-12-11 12:00（台灣時間）" in text and "輸入 · 分類：仇恨" in text
    assert SECRET not in str(card.to_components())
    ids = [c.custom_id for c in card.walk_children() if getattr(c, "custom_id", None)]
    assert ids == ["sa:1:mod:2:view", "sa:1:mod:2:false", "sa:1:mod:2:confirm"]
    assert within_limits(card)


async def test_events_within_ten_minutes_share_one_message(world: World) -> None:
    await world.block("一")
    world.now += timedelta(minutes=9)
    await world.block("二")
    assert len(world.dm.cards) == 1
    edited = text_of(world.dm.messages[0].edit.await_args.kwargs["view"])
    assert "共 **2** 筆待處理，這是 `#1`" in edited  # 還沒處理的那筆不換掉
    world.now += timedelta(minutes=1)
    await world.block("三")
    assert len(world.dm.cards) == 2 and "**3** 筆待處理，這是 `#3`" in text_of(world.dm.cards[1])


async def test_deleted_message_is_sent_again(world: World) -> None:
    await world.block("一")
    gone = discord.NotFound(MagicMock(status=404, reason=""), "Unknown Message")
    world.dm.messages[0].edit.side_effect = gone
    await world.block("二")
    assert len(world.dm.cards) == 2


async def test_false_positive_moves_to_next_event_then_done(world: World) -> None:
    await world.block("一")
    await world.block("二")
    first = await world.press(1, "false")
    first.response.defer.assert_awaited_once()
    text = text_of(first.edit_original_response.await_args.kwargs["view"])
    assert "✅ 事件 #1 標為誤判" in text and "共 **1** 筆待處理，這是 `#2`" in text
    assert "一" in text_of(world.told.await_args.kwargs["view"])  # 本人收到附原文的私訊

    last = await world.press(2, "confirm")
    text = text_of(last.edit_original_response.await_args.kwargs["view"])
    assert "事件 #2 標為確認" in text and ALL_DONE in text
    statuses = [e.status for e in (await world.repo.events(statuses=None, limit=9))[0]]
    assert statuses == ["confirmed", "false_positive"]
    # 都處理完之後又有新的：另外傳一則才會跳通知
    await world.block("三")
    assert len(world.dm.cards) == 2


async def test_view_is_audited_and_only_shown_to_the_presser(world: World) -> None:
    await world.block(category=Category.MINORS)
    refused = await world.press(1, "false")
    refused.response.send_message.assert_awaited_once_with(NEEDS_VIEW, ephemeral=True)
    viewed = await world.press(1, "view")
    shown = viewed.response.send_message.await_args.kwargs
    assert SECRET in text_of(shown["view"]) and shown["ephemeral"] is True
    viewed.edit_original_response.assert_not_awaited()  # 原文不留在通知上
    assert (await world.audit.recent(1))[0].action == "moderation.view"
    await world.press(1, "false")
    event = await world.repo.get(1)
    assert event is not None and event.status == "false_positive"
    assert await world.access.blocks() == []  # 兒少的自動冷卻一起解除


async def test_blocked_image_is_shown_behind_a_spoiler(world: World, tmp_path: Path) -> None:
    """#691：圖片只給按的人看、蓋上防雷；看過才能標誤判，並告訴本人可以再傳同一個檔案。"""
    world.repo._images = BlockedImages(tmp_path, master_key=KEY, clock=lambda: world.now)

    async def block(category: Category) -> None:
        verdict = Verdict(Action.BLOCK, frozenset({category}), "stub")
        await world.recorder.record(
            ModerationEvent(
                USER, 10, 20, "s1", "image", verdict, "a1", "看圖", ("image/png", b"png")
            )
        )

    await block(Category.THREAT)
    refused = await world.press(1, "false")
    refused.response.send_message.assert_awaited_once_with(NEEDS_VIEW, ephemeral=True)
    viewed = await world.press(1, "view")
    viewed.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    shown = viewed.followup.send.await_args.kwargs
    assert shown["ephemeral"] is True and "看圖" in text_of(shown["view"])
    [file] = shown["files"]
    assert file.fp.read() == b"png" and file.filename == "blocked.png"
    [gallery] = [i for i in shown["view"].walk_children() if isinstance(i, ui.MediaGallery)]
    assert [(i.media.url, i.spoiler) for i in gallery.items] == [("attachment://blocked.png", True)]
    actions = [entry.action for entry in await world.audit.recent(2)]
    assert sorted(actions) == ["moderation.view", "moderation.view_image"]
    await world.press(1, "false")
    assert "同一個檔案在 7 天內不會再被擋下" in text_of(world.told.await_args.kwargs["view"])

    # 兒少分類：沒有保存，看不到圖片，但可以標誤判
    await block(Category.MINORS)
    viewed = await world.press(2, "view")
    shown = viewed.followup.send.await_args.kwargs
    assert shown["files"] == [] and IMAGE_GONE in text_of(shown["view"])
    await world.press(2, "false")
    assert "仍然可能被擋下" in text_of(world.told.await_args.kwargs["view"])


@pytest.mark.parametrize("action", ["view", "false", "confirm"])
async def test_only_creator_can_press(world: World, action: str) -> None:
    await world.block()
    for user in (OTHER_DEV, USER):
        click = await world.press(1, action, user=user)
        click.response.send_message.assert_awaited_once_with(DENIED, ephemeral=True)
    # 創造者也要有 Developer 權限
    world.alerts._creator_id = USER
    click = await world.press(1, action, user=USER)
    click.response.send_message.assert_awaited_once_with(DENIED, ephemeral=True)
    event = await world.repo.get(1)
    assert event is not None and event.status == "pending"


async def test_already_handled_event_is_not_handled_twice(world: World) -> None:
    await world.block()
    await world.press(1, "confirm")
    again = await world.press(1, "false")
    text = text_of(again.edit_original_response.await_args.kwargs["view"])
    assert RESOLVED_ELSEWHERE in text
    event = await world.repo.get(1)
    assert event is not None and event.status == "confirmed"
    world.told.assert_not_awaited()


async def test_failed_alert_never_affects_moderation(world: World) -> None:
    world.dm.refused = True
    await world.block()
    world.alerts._send = AsyncMock(side_effect=RuntimeError(SECRET))
    with capture_logs() as logs:
        await world.block("二")
    assert [e["event"] for e in logs if e["log_level"] == "error"] == ["moderation_alert_failed"]
    assert await world.repo.pending_count() == 2


async def test_old_button_does_nothing(world: World) -> None:
    await world.block()
    button_cls = make_alert_button(world.alerts)
    template = button_cls.__discord_ui_compiled_template__  # type: ignore[attr-defined]
    match = re.fullmatch(template, "sa:0:mod:1:false")
    button = await button_cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
    interaction = MagicMock()
    interaction.response.send_message = AsyncMock()
    await button.callback(interaction)
    interaction.response.send_message.assert_awaited_once_with(theme.EXPIRED_BUTTON, ephemeral=True)


async def test_card_shows_private_place(world: World) -> None:
    await world.block()
    event = await world.repo.get(1)
    assert event is not None
    object.__setattr__(event, "guild_id", None)
    assert "地方：私訊" in text_of(alert_card(event, 1))
