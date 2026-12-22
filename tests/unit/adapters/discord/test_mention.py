"""`@bot 內容`：@回覆頻道與 D17 提示（11 §1.4，#133）。"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord

from shield_ai.adapters.discord.client import ShieldBot
from shield_ai.adapters.discord.mention import (
    ADMIN_LINE,
    GONE,
    HINT_SECONDS,
    NOT_OWNER,
    HintLimiter,
    hint_view,
    make_send_button,
    mention_text,
    send_custom_id,
    send_hint,
)
from shield_ai.adapters.discord.ui.budget import within_limits
from shield_ai.agent.inbound import InboundMessage

BOT = 999
USER = 7
CHANNEL = 20


def dumped(view: Any) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


def test_mention_text() -> None:
    assert mention_text(f"<@{BOT}> 今天天氣如何", BOT) == "今天天氣如何"
    assert mention_text(f"幫我 <@!{BOT}> 翻譯\nhello", BOT) == "幫我  翻譯\nhello"
    # 單純 @、沒有 @bot（回覆的自動提及不在內容裡）、@ 別人
    assert mention_text(f"<@{BOT}>  ", BOT) is None
    assert mention_text("今天天氣如何", BOT) is None
    assert mention_text("<@123> 你好", BOT) is None


def test_limiter_once_per_user_channel_per_day() -> None:
    now = [datetime(2026, 12, 11, tzinfo=UTC)]
    limiter = HintLimiter(clock=lambda: now[0])
    assert limiter.allow(USER, CHANNEL)
    assert not limiter.allow(USER, CHANNEL)
    # 別的頻道、別人各算各的
    assert limiter.allow(USER, CHANNEL + 1) and limiter.allow(USER + 1, CHANNEL)
    now[0] += timedelta(hours=23, minutes=59)
    assert not limiter.allow(USER, CHANNEL)
    now[0] += timedelta(minutes=1)
    assert limiter.allow(USER, CHANNEL)


def test_hint_view() -> None:
    member = hint_view("&", USER, 42, admin=False)
    assert within_limits(member)
    text = dumped(member)
    assert "`&問 你的問題`" in text and ADMIN_LINE not in text
    assert send_custom_id(USER, 42) in text
    admin = dumped(hint_view("metaai", USER, 42, admin=True))
    assert "`metaai 問 你的問題`" in admin and ADMIN_LINE in admin


def _message(*, can_send: bool = True, manage_guild: bool = False) -> Any:
    author = MagicMock(spec=discord.Member, id=USER, display_name="小明", roles=[])
    author.bot = False
    author.guild_permissions = SimpleNamespace(manage_guild=manage_guild)
    channel = MagicMock(spec=discord.TextChannel, id=CHANNEL)
    channel.permissions_for.return_value = SimpleNamespace(send_messages=can_send)
    return SimpleNamespace(
        id=42,
        guild=SimpleNamespace(id=30, me=object()),
        author=author,
        channel=channel,
        content=f"<@{BOT}> 你好",
        reply=AsyncMock(),
        attachments=[],
        reference=None,
    )


async def test_send_hint_is_fixed_text_deleted_after_30s_once() -> None:
    message = _message(manage_guild=True)
    limiter = HintLimiter()
    await send_hint(message, "&", limiter)
    await send_hint(message, "&", limiter)
    message.reply.assert_awaited_once()
    kwargs = message.reply.await_args.kwargs
    assert kwargs["delete_after"] == HINT_SECONDS and not kwargs["mention_author"]
    assert ADMIN_LINE in dumped(kwargs["view"])


async def test_no_hint_where_bot_cannot_speak() -> None:
    message = _message(can_send=False)
    await send_hint(message, "&", HintLimiter())
    message.reply.assert_not_awaited()


async def test_hint_in_a_thread_uses_the_thread_permission() -> None:
    message = _message()
    message.channel = MagicMock(spec=discord.Thread, id=CHANNEL)
    message.channel.permissions_for.return_value = discord.Permissions(
        send_messages_in_threads=True
    )
    await send_hint(message, "&", HintLimiter())
    message.reply.assert_awaited_once()


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.deferred = False

    async def send_message(self, content: str, **_: Any) -> None:
        self.sent.append(content)

    async def defer(self) -> None:
        self.deferred = True


def _press(user_id: int, original: Any) -> Any:
    channel = MagicMock(spec=discord.TextChannel)
    channel.fetch_message = AsyncMock(return_value=original)
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        channel=channel,
        message=SimpleNamespace(delete=AsyncMock()),
        response=FakeResponse(),
    )


async def test_send_button_only_owner_and_asks() -> None:
    asked: list[tuple[Any, str]] = []

    async def ask(message: Any, text: str) -> None:
        asked.append((message, text))

    button = make_send_button(ask, lambda: BOT)(send_custom_id(USER, 42))
    original = _message()

    other = _press(USER + 1, original)
    await button.callback(other)
    assert other.response.sent == [NOT_OWNER] and not asked

    owner = _press(USER, original)
    await button.callback(owner)
    assert asked == [(original, "你好")]
    assert owner.response.deferred
    owner.message.delete.assert_awaited_once()


async def test_send_button_original_deleted() -> None:
    async def ask(message: Any, text: str) -> None:
        raise AssertionError

    button = make_send_button(ask, lambda: BOT)(send_custom_id(USER, 42))
    press = _press(USER, None)
    press.channel.fetch_message = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404, reason="x"), "gone")
    )
    await button.callback(press)
    assert press.response.sent == [GONE]


async def _bot_with(
    tmp_path: Path, opened: tuple[int, ...], *, hint: bool = True
) -> tuple[ShieldBot, list[Any]]:
    received: list[Any] = []

    async def handler(inbound: InboundMessage, *, anchor: int | None = None, **_: Any) -> None:
        received.append((inbound, anchor))

    async def reply_channels(guild_id: int) -> tuple[int, ...]:
        return opened

    async def mention_hint(guild_id: int) -> bool:
        return hint

    bot = ShieldBot(
        dev_guild_id=None,
        sync_state_path=tmp_path / "s",
        on_inbound=handler,
        reply_channels=reply_channels,
        mention_hint=mention_hint,
    )
    bot._connection.user = SimpleNamespace(id=BOT)  # type: ignore[assignment]
    return bot, received


async def test_mention_in_open_channel_is_ask(tmp_path: Path) -> None:
    bot, received = await _bot_with(tmp_path, (CHANNEL,))
    message = _message()
    await bot.on_message(message)
    bot._connection.user = None
    await bot.close()
    [(inbound, anchor)] = received
    assert (inbound.command, inbound.text, anchor) == ("問", "你好", 42)
    message.reply.assert_not_awaited()


async def test_mention_in_closed_channel_shows_hint(tmp_path: Path) -> None:
    bot, received = await _bot_with(tmp_path, ())
    message = _message()
    await bot.on_message(message)
    # 「📨 直接送出」：當成 &問 處理，回答卡回覆原訊息
    await bot._ask_message(message, "你好")
    bot._connection.user = None
    await bot.close()
    message.reply.assert_awaited_once()
    [(inbound, anchor)] = received
    assert (inbound.command, inbound.text, anchor) == ("問", "你好", 42)


async def test_mention_hint_off_does_not_reply(tmp_path: Path) -> None:
    """`/伺服器設定` 關掉提示：沒開放的頻道 @bot 不回應（11 §1.2）。"""
    bot, received = await _bot_with(tmp_path, (), hint=False)
    message = _message()
    await bot.on_message(message)
    bot._connection.user = None
    await bot.close()
    message.reply.assert_not_awaited()
    assert received == []
