"""`/設定` →「🔔 通知」：長任務完成時 @ 或私訊（10 §3，#135）。"""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import discord
import pytest

from shield_ai.app.notify import DONE, Notifier
from shield_ai.memory.profile import ProfileStore
from shield_ai.scheduler import Delivery


class FakeChannel:
    def __init__(self, *, fail: Exception | None = None) -> None:
        self.sent: list[tuple[str, Any]] = []
        self.fail = fail

    async def send(self, content: str, *, allowed_mentions: Any = None) -> None:
        if self.fail is not None:
            raise self.fail
        self.sent.append((content, allowed_mentions))


def notifier(store: ProfileStore, channel: FakeChannel, dm: FakeChannel) -> Notifier:
    async def open_dm(user_id: int) -> Any:
        return dm

    return Notifier(store, lambda _: channel, open_dm)  # type: ignore[arg-type,return-value]


CARD = type("Card", (), {"jump_url": "https://discord.com/channels/1/2/3"})()


async def test_default_sends_dm(profile_store: ProfileStore) -> None:
    # 編輯卡片不會跳通知：沒有設定過的人用私訊（#579）
    channel, dm = FakeChannel(), FakeChannel()
    await notifier(profile_store, channel, dm).task_done(1, 2, CARD)
    assert channel.sent == [] and dm.sent == [(f"{DONE}：{CARD.jump_url}", None)]
    assert await notifier(profile_store, channel, dm).allows_dm(1)


async def test_card_mode_sends_nothing(profile_store: ProfileStore) -> None:
    await profile_store.update(1, notify_mode="card")
    channel, dm = FakeChannel(), FakeChannel()
    await notifier(profile_store, channel, dm).task_done(1, 2, CARD)
    assert channel.sent == [] and dm.sent == []


async def test_mention_pings_only_the_user(profile_store: ProfileStore) -> None:
    await profile_store.update(1, notify_mode="mention")
    channel, dm = FakeChannel(), FakeChannel()
    await notifier(profile_store, channel, dm).task_done(1, 2, CARD)
    [(text, mentions)] = channel.sent
    assert text.startswith("<@1> " + DONE) and CARD.jump_url in text
    assert mentions.everyone is False and mentions.roles is False
    assert [u.id for u in mentions.users] == [1]


async def test_dm_respects_allow_dm(profile_store: ProfileStore) -> None:
    await profile_store.update(1, notify_mode="dm")
    channel, dm = FakeChannel(), FakeChannel()
    await notifier(profile_store, channel, dm).task_done(1, 2, None)
    assert dm.sent == [(DONE + "。", None)]

    await profile_store.update(1, allow_dm=False)
    dm.sent.clear()
    await notifier(profile_store, channel, dm).task_done(1, 2, CARD)
    assert dm.sent == [] and channel.sent == []
    assert not await notifier(profile_store, channel, dm).allows_dm(1)


@pytest.mark.parametrize(
    "error",
    [
        discord.Forbidden(MagicMock(status=403, reason="x"), "no"),
        aiohttp.ServerDisconnectedError(),
    ],
)
async def test_send_failure_is_swallowed(profile_store: ProfileStore, error: Exception) -> None:
    await profile_store.update(1, notify_mode="mention")
    await notifier(profile_store, FakeChannel(fail=error), FakeChannel()).task_done(1, 2, CARD)


async def test_remind_sends_dm_without_pings(profile_store: ProfileStore) -> None:
    channel, dm = FakeChannel(), FakeChannel()
    target = notifier(profile_store, channel, dm)
    planned = datetime(2026, 12, 24, 2, tzinfo=UTC)
    assert await target.remind(1, "繳費 @everyone", None) is Delivery.SENT
    assert await target.remind(1, "繳費", planned) is Delivery.SENT
    [(on_time, mentions), (late, _)] = dm.sent
    assert on_time == "⏰ 繳費 @everyone" and mentions.everyone is False
    assert late.startswith("⏰ 繳費\n") and f"<t:{int(planned.timestamp())}:f>" in late
    assert channel.sent == []


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (discord.Forbidden(MagicMock(status=403, reason="x"), "no"), Delivery.REFUSED),
        (aiohttp.ServerDisconnectedError(), Delivery.FAILED),
    ],
)
async def test_remind_reports_failures(
    profile_store: ProfileStore, error: Exception, expected: Delivery
) -> None:
    target = notifier(profile_store, FakeChannel(), FakeChannel(fail=error))
    assert await target.remind(1, "繳費", None) is expected


async def test_remind_respects_allow_dm(profile_store: ProfileStore) -> None:
    await profile_store.update(1, allow_dm=False)
    dm = FakeChannel()
    assert await notifier(profile_store, FakeChannel(), dm).remind(1, "繳費", None) is (
        Delivery.REFUSED
    )
    assert dm.sent == []
