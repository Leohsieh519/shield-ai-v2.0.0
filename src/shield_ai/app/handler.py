"""`&問` / 私訊 → Agent → 回答卡（接到 `ShieldBot` 的 `on_inbound`）。"""

import uuid
from collections.abc import Callable
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.client import InboundHandler
from shield_ai.adapters.discord.prefix import ASK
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


def make_inbound_handler(agent: Agent, channel: ChannelLookup) -> InboundHandler:
    """`channel(id)` 回傳可以發訊息的頻道；正式環境用 `bot.get_partial_messageable`。"""

    async def handle(inbound: InboundMessage) -> None:
        if inbound.command != ASK:
            # 目前只接 `問`。`&新對話` 等其他指令由 Discord 端接上（重設對話用
            # `AgentServices.memory.reset`）；在那之前忽略，不要當成空白問題送進 Agent 花 token。
            return
        session_id = uuid.uuid4().hex
        renderer = AnswerRenderer(ChannelSink(channel(place_id(inbound.scope))))
        state = await renderer.run(agent.run_turn(inbound, session_id=session_id))
        if state.deleted:
            # 使用者刪掉了卡片：不要讓 Agent 在背景繼續花錢。
            await agent.cancel(session_id)

    return handle
