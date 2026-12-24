"""排程時間到時，自動跑一個 Agent 回合，結果私訊本人（01 §5.10、#586）。

- 和一般提問走同一條路：審查、配額、扣點、預算都照舊。
- 沒有人在場（`InboundMessage.unattended`）：工具限制與不讀寫對話紀錄由 Agent 迴圈負責。
- 先送出卡片再開始：私訊傳不進去時不呼叫模型。
"""

import uuid
from datetime import datetime

import discord

from shield_ai.adapters.discord.branch import follow_custom_id
from shield_ai.adapters.discord.interactions import stop_custom_id
from shield_ai.adapters.discord.renderer import AnswerRenderer
from shield_ai.adapters.discord.ui.cards.answer import AnswerState, render_answer
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.agent.protocol import Agent
from shield_ai.app.handler import ChannelSink, RunningAnswers, finish_turn, run_card, track_card
from shield_ai.app.notify import Notifier
from shield_ai.app.tasks import STOPPED
from shield_ai.memory.writes import TurnWrites
from shield_ai.scheduler import Delivery
from shield_ai.storage.sessions import SessionRepo

HEADER_CHARS = 100


def header(prompt: str, planned: datetime | None) -> str:
    """卡片最上面的一行：這是哪一個排程。"""
    text = " ".join(prompt.split())
    if len(text) > HEADER_CHARS:
        text = text[: HEADER_CHARS - 1] + "…"
    late = f"（原本是 {discord.utils.format_dt(planned, 'f')}）" if planned else ""
    return f"🗓 排程{late}：{text}"


class AutoRun:
    def __init__(
        self,
        agent: Agent,
        running: RunningAnswers,
        sessions: SessionRepo,
        writes: TurnWrites,
        notifier: Notifier,
    ) -> None:
        self._agent = agent
        self._running = running
        self._sessions = sessions
        self._writes = writes
        self._notifier = notifier

    async def run(self, user_id: int, prompt: str, planned: datetime | None) -> Delivery:
        """`planned` 是晚了的時候原本的時間。"""
        session_id = uuid.uuid4().hex
        title = header(prompt, planned)
        stop_id = stop_custom_id(session_id, user_id)
        view = render_answer(AnswerState(stop_id=stop_id, answered=title), "")
        message = await self._notifier.dm(user_id, view=view)
        if isinstance(message, Delivery):
            return message
        renderer = AnswerRenderer(
            ChannelSink(message.channel),
            stop_id=stop_id,
            follow_id=follow_custom_id(session_id, user_id),
            asker=(session_id, user_id),
            handles=[message],
            answered=title,
        )
        renderer.state.task_id = session_id
        place = message.channel.id
        inbound = InboundMessage(
            "discord", UserRef(user_id, ""), Scope(place, bot_dm=True), prompt, unattended=True
        )
        self._writes.begin(session_id)
        events = track_card(
            self._agent.run_turn(inbound, session_id=session_id),
            renderer,
            self._sessions,
            session_id,
        )
        with self._running.track(session_id):
            state = await run_card(self._agent, session_id, renderer, events)
        if state.deleted:
            await self._agent.cancel(session_id)
        await finish_turn(
            session_id,
            user_id,
            renderer,
            self._running,
            place=place,
            inputs=None,
            writes=self._writes,
            notifier=self._notifier,
        )
        # 使用者自己按了停止不算失敗
        return Delivery.ERROR if state.error not in (None, STOPPED) else Delivery.SENT
