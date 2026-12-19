"""核准區塊的按鈕：允許一次、本任務都允許、拒絕（07 §7，#269）。

只有觸發者本人能按：`custom_id` 裡沒有提問者，從 DB 的等待狀態讀（伺服器端檢查）。
先回應 interaction（3 秒期限）再呼叫 `Agent.approve`，在同一張卡片上接著畫。
過期的交給 Agent 判斷，卡片上顯示「已經逾時，操作沒有執行」。
"""

import discord

from shield_ai.adapters.discord.approval import (
    APPROVAL_BUSY,
    APPROVAL_ENDED,
    approval_not_owner,
)
from shield_ai.adapters.discord.branch import follow_custom_id
from shield_ai.adapters.discord.interaction_sink import InteractionSink, can_post
from shield_ai.adapters.discord.interactions import stop_custom_id
from shield_ai.adapters.discord.renderer import AnswerRenderer
from shield_ai.agent.protocol import Agent, Decision
from shield_ai.agent.turn import load
from shield_ai.app.handler import ChannelSink, RunningAnswers, note_memories, run_card, track_card
from shield_ai.memory.writes import TurnWrites
from shield_ai.storage.sessions import SessionRepo

DECIDED = {"once": "✔ 允許一次", "session": "✔ 本任務都允許", "deny": "✖ 已拒絕"}
"""決定後卡片最上面的一行紀錄。"""


class PendingApprovals:
    def __init__(
        self,
        agent: Agent,
        sessions: SessionRepo,
        running: RunningAnswers,
        writes: TurnWrites | None = None,
    ) -> None:
        self._agent = agent
        self._sessions = sessions
        self._running = running
        self._writes = writes
        self._pressed: set[str] = set()

    async def press(
        self, interaction: discord.Interaction, session_id: str, decision: Decision
    ) -> None:
        message = interaction.message
        stored = await self._sessions.peek_approval(session_id)
        turn = load(stored.state) if stored is not None else None
        if message is None or stored is None or turn is None or turn.approval_call_id is None:
            await interaction.response.send_message(APPROVAL_ENDED, ephemeral=True)
            return
        if interaction.user.id != stored.user_id:
            await interaction.response.send_message(
                approval_not_owner(stored.user_id), ephemeral=True
            )
            return
        # 連點兩下、或同時按了兩顆：只處理第一次。檢查和加入之間不能有 await
        if session_id in self._pressed:
            await interaction.response.send_message(APPROVAL_BUSY, ephemeral=True)
            return
        self._pressed.add(session_id)
        try:
            await interaction.response.defer()
            # bot 不能自己發訊息的地方，卡片要經由這次 interaction 編輯（D6）
            sink = (
                ChannelSink(message.channel)
                if can_post(interaction)
                else InteractionSink(interaction, original=message)
            )
            owner_id = stored.user_id
            renderer = AnswerRenderer(
                sink,
                stop_id=stop_custom_id(session_id, owner_id),
                follow_id=follow_custom_id(session_id, owner_id),
                asker=(session_id, owner_id),
                handles=[message],
                answered=DECIDED[decision],
            )
            if isinstance(sink, ChannelSink):
                renderer.state.task_id = session_id
            events = track_card(
                self._agent.approve(session_id, turn.approval_call_id, decision),
                renderer,
                self._sessions,
                session_id,
            )
            events = note_memories(events, renderer, self._writes, session_id, owner_id)
            with self._running.track(session_id):
                state = await run_card(self._agent, session_id, renderer, events)
            if state.deleted:
                await self._agent.cancel(session_id)
            if self._writes is not None and not state.waiting and not state.paused:
                self._writes.end(session_id)
        finally:
            self._pressed.discard(session_id)
