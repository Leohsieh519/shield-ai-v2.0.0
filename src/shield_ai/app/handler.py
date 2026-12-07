"""前綴指令與私訊的處理（接到 `ShieldBot` 的 `on_inbound`）。

- `&問` / 私訊 → Agent → 回答卡。
- `&新對話` → 結束這位使用者在這個地方的對話。
"""

import uuid
from collections.abc import Callable
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.client import InboundHandler
from shield_ai.adapters.discord.commands import NEW_CHAT_REPLY, NewChatHandler
from shield_ai.adapters.discord.prefix import ASK, NEW_CHAT
from shield_ai.adapters.discord.renderer import AnswerRenderer
from shield_ai.agent.inbound import InboundMessage
from shield_ai.agent.protocol import Agent
from shield_ai.memory.session import place_id

ChannelLookup = Callable[[int], discord.abc.Messageable]


class ChannelSink:
    """`AnswerRenderer` 的 `MessageSink`：在頻道發卡片、之後原地編輯。"""

    def __init__(self, channel: discord.abc.Messageable) -> None:
        self._channel = channel

    async def send(self, view: ui.LayoutView) -> Any:
        return await self._channel.send(view=view)

    async def edit(self, handle: Any, view: ui.LayoutView) -> None:
        await handle.edit(view=view)


def make_inbound_handler(
    agent: Agent, reset: NewChatHandler, channel: ChannelLookup
) -> InboundHandler:
    """`channel(id)` 回傳可以發訊息的頻道；正式環境用 `bot.get_partial_messageable`。

    `reset` 是 `ConversationMemory.reset`，和 Slash `/新對話` 共用。
    """

    async def handle(inbound: InboundMessage) -> None:
        if inbound.command == NEW_CHAT:
            # 不送進模型、不計用量。前綴指令沒辦法回 ephemeral，在伺服器裡標出是誰的對話。
            await reset(inbound.user.id, inbound.scope)
            reply = NEW_CHAT_REPLY
            if inbound.scope.guild_id is not None:
                reply = f"<@{inbound.user.id}> {reply}"
            await channel(place_id(inbound.scope)).send(reply)
            return
        if inbound.command != ASK:
            # 其他指令還沒實作：不要當成空白問題送進 Agent 花 token。
            return
        session_id = uuid.uuid4().hex
        renderer = AnswerRenderer(ChannelSink(channel(place_id(inbound.scope))))
        state = await renderer.run(agent.run_turn(inbound, session_id=session_id))
        if state.deleted:
            # 使用者刪掉了卡片：不要讓 Agent 在背景繼續花錢。
            await agent.cancel(session_id)

    return handle
