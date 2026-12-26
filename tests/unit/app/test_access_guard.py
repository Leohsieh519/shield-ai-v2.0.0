import json
from types import SimpleNamespace
from typing import Any

import discord

from shield_ai.adapters.discord.branch import CardBranch
from shield_ai.adapters.discord.quote import Quote
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.app.handler import REFUSAL_S, ButtonAccess, GuardedInbound
from shield_ai.control.access import MAINTENANCE_REPLY, Decision


class FakeGate:
    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        self.checked: list[tuple[int, int | None, int]] = []

    async def check(self, user_id: int, guild_id: int | None, channel_id: int) -> Decision:
        self.checked.append((user_id, guild_id, channel_id))
        return self.decision


class FakeChannel:
    def __init__(self) -> None:
        self.views: list[Any] = []
        self.references: list[discord.MessageReference | None] = []
        self.deleted_after: list[int] = []

    async def send(
        self, *, view: Any, reference: discord.MessageReference | None = None, **_: Any
    ) -> Any:
        self.views.append(view)
        self.references.append(reference)
        return self

    async def delete(self, *, delay: int) -> None:
        self.deleted_after.append(delay)


class FakeSink:
    def __init__(self) -> None:
        self.views: list[Any] = []

    async def send(self, view: Any) -> None:
        self.views.append(view)

    async def edit(self, handle: Any, view: Any) -> None:
        raise AssertionError


def text_of(view: Any) -> str:
    return json.dumps(view.to_components(), ensure_ascii=False)


THREAD = Scope(channel_id=10, guild_id=1, thread_id=30)
MESSAGE = InboundMessage("discord", UserRef(7, "Leo"), THREAD, "台中天氣？")


async def test_allowed_goes_to_handler() -> None:
    calls: list[tuple[InboundMessage, int | None, Any, Any, Any]] = []

    async def handle(
        inbound: InboundMessage,
        *,
        anchor: int | None = None,
        sink: Any = None,
        branch: Any = None,
        quote: Any = None,
    ) -> None:
        calls.append((inbound, anchor, sink, branch, quote))

    gate = FakeGate(Decision(True))
    # 回覆回答卡時的分支資訊（#129）與引用（#128）要原樣交給 handler
    card = CardBranch(2, running=False, question="q", answer="a")
    quote = Quote("sangege", "原文")
    await GuardedInbound(gate, handle, lambda _: FakeChannel())(  # type: ignore[arg-type,return-value]
        MESSAGE, anchor=5, branch=card, quote=quote
    )
    # 討論串用上層頻道判斷黑名單：封鎖頻道時，底下的討論串也一起擋
    assert gate.checked == [(7, 1, 10)]
    assert calls == [(MESSAGE, 5, None, card, quote)]


async def test_blocked_replies_without_calling_handler() -> None:
    async def handle(
        inbound: InboundMessage, *, anchor: int | None = None, sink: Any = None
    ) -> None:
        raise AssertionError("被擋下時不能送進 Agent")

    channels = {30: FakeChannel()}
    gate = FakeGate(Decision(False, MAINTENANCE_REPLY))
    await GuardedInbound(gate, handle, channels.__getitem__)(MESSAGE, anchor=5)  # type: ignore[arg-type]
    ((view,), (reference,)) = (channels[30].views, channels[30].references)
    assert MAINTENANCE_REPLY in text_of(view)
    assert reference is not None and reference.message_id == 5  # 回覆使用者的訊息
    # 一般訊息的回覆一定是公開的，所以過一陣子刪掉（#645）
    assert channels[30].deleted_after == [REFUSAL_S] and "自動刪除" in text_of(view)


async def test_blocked_reply_in_dm_stays() -> None:
    async def handle(inbound: InboundMessage, **_: Any) -> None:
        raise AssertionError("被擋下時不能送進 Agent")

    channel = FakeChannel()
    inbound = InboundMessage("discord", UserRef(7, "Leo"), Scope(channel_id=10), "台中天氣？")
    guarded = GuardedInbound(
        FakeGate(Decision(False, MAINTENANCE_REPLY)), handle, lambda _: channel
    )  # type: ignore[arg-type,return-value]
    assert await guarded.refusal(inbound) == MAINTENANCE_REPLY
    await guarded(inbound)
    (view,) = channel.views
    assert channel.deleted_after == [] and "自動刪除" not in text_of(view)


async def test_blocked_reply_goes_to_interaction_sink() -> None:
    async def handle(
        inbound: InboundMessage, *, anchor: int | None = None, sink: Any = None
    ) -> None:
        raise AssertionError("被擋下時不能送進 Agent")

    def no_channel(_: int) -> Any:
        raise AssertionError("bot 不能發訊息的地方要寫在 interaction 回覆上")

    sink = FakeSink()
    gate = FakeGate(Decision(False, MAINTENANCE_REPLY))
    await GuardedInbound(gate, handle, no_channel)(MESSAGE, sink=sink)  # type: ignore[arg-type]
    (view,) = sink.views
    assert MAINTENANCE_REPLY in text_of(view)


def button(user_id: int) -> Any:
    channel = discord.Object(10)
    return SimpleNamespace(user=discord.Object(user_id), channel=channel, guild_id=1)


async def test_buttons_check_presser_and_owner() -> None:
    gate = FakeGate(Decision(True))
    assert await ButtonAccess(gate).refusal(button(7), 7) is None
    assert gate.checked == [(7, 1, 10)]
    # 核准的人不一定是提問的人：兩個人都要能使用
    gate.checked.clear()
    assert await ButtonAccess(gate).refusal(button(8), 7) is None
    assert gate.checked == [(8, 1, 10), (7, 1, 10)]
    gate = FakeGate(Decision(False, MAINTENANCE_REPLY))
    assert await ButtonAccess(gate).refusal(button(7), 7) == MAINTENANCE_REPLY
