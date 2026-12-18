"""bot 重啟後暫停的任務（#255，07 §4.2）。

- 啟動時（`restore`）：上次還在執行中的 Session 改成暫停，記得位置的卡片換成暫停卡片。
  不自動重跑：有副作用的工具可能被呼叫兩次（#253）。
- 「▶ 繼續」（`press`）→ `Agent.proceed`，在同一張卡片上接著畫；「⏹ 停止」→ `Agent.cancel`。
  只有提問者本人能按（從 DB 讀，`custom_id` 裡沒有提問者）。
"""

from datetime import UTC, datetime

import discord
import structlog

from shield_ai.adapters.discord.branch import follow_custom_id
from shield_ai.adapters.discord.interactions import stop_custom_id
from shield_ai.adapters.discord.renderer import AnswerRenderer
from shield_ai.adapters.discord.task import (
    PROCEED,
    TASK_ENDED,
    render_paused,
    task_not_owner,
)
from shield_ai.adapters.discord.ui.cards.answer import AnswerState, render_answer
from shield_ai.agent.loop import PAUSED_TTL
from shield_ai.agent.protocol import Agent
from shield_ai.agent.turn import load
from shield_ai.app.handler import (
    ChannelLookup,
    ChannelSink,
    RunningAnswers,
    note_memories,
    run_card,
    track_card,
)
from shield_ai.memory.writes import TurnWrites
from shield_ai.storage.sessions import SessionRepo

log = structlog.get_logger(__name__)

STOPPED = "已停止"


class PausedTasks:
    def __init__(
        self,
        agent: Agent,
        sessions: SessionRepo,
        running: RunningAnswers,
        channel: ChannelLookup,
        writes: TurnWrites | None = None,
    ) -> None:
        self._agent = agent
        self._sessions = sessions
        self._running = running
        self._channel = channel
        self._writes = writes
        self._pressed: set[str] = set()

    async def restore(self) -> None:
        """bot 啟動時呼叫一次（重新連線時不能再呼叫：會把這個行程的回答也改成暫停）。"""
        now = datetime.now(UTC)
        try:
            paused = await self._sessions.pause_running(now, now + PAUSED_TTL)
        except Exception:
            log.exception("暫停上次的任務失敗")
            return
        log.info("sessions_paused", count=len(paused))
        for session in paused:
            if session.card_channel_id is None or session.card_message_id is None:
                continue
            turn = load(session.state)
            view = render_paused(session.session_id, turn.plan if turn is not None else ())
            channel = self._channel(session.card_channel_id)
            try:
                await channel.get_partial_message(session.card_message_id).edit(view=view)  # type: ignore[attr-defined]
            except discord.HTTPException as exc:
                # 卡片被刪掉、或沒有權限了：使用者沒辦法按繼續，等過期
                log.warning("paused_card_edit_failed", status=exc.status)

    async def press(self, interaction: discord.Interaction, session_id: str, action: str) -> None:
        # 連點兩下、或兩個人同時按：只處理第一次（檢查和加入之間不能有 await）
        if session_id in self._pressed or interaction.message is None:
            await interaction.response.defer()
            return
        self._pressed.add(session_id)
        try:
            paused = await self._sessions.peek_paused(session_id)
            if paused is None or paused.expires_at < datetime.now(UTC):
                await interaction.response.send_message(TASK_ENDED, ephemeral=True)
                return
            if interaction.user.id != paused.user_id:
                await interaction.response.send_message(
                    task_not_owner(paused.user_id), ephemeral=True
                )
                return
            turn = load(paused.state)
            plan = turn.plan if turn is not None else ()
            if action != PROCEED:
                await self._agent.cancel(session_id)
                state = AnswerState(status=None, plan=plan, error=STOPPED)
                await interaction.response.edit_message(view=render_answer(state, ""))
                return
            await interaction.response.defer()
            await self._proceed(session_id, paused.user_id, interaction.message)
        finally:
            self._pressed.discard(session_id)

    async def _proceed(self, session_id: str, owner_id: int, message: discord.Message) -> None:
        renderer = AnswerRenderer(
            ChannelSink(message.channel),
            stop_id=stop_custom_id(session_id, owner_id),
            follow_id=follow_custom_id(session_id, owner_id),
            asker=(session_id, owner_id),
            handles=[message],
        )
        events = track_card(self._agent.proceed(session_id), renderer, self._sessions, session_id)
        events = note_memories(events, renderer, self._writes, session_id, owner_id)
        with self._running.track(session_id):
            state = await run_card(self._agent, session_id, renderer, events)
        if state.deleted:
            await self._agent.cancel(session_id)
        if self._writes is not None and state.asking is None:
            self._writes.end(session_id)
