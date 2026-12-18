"""任務卡的控制鈕：暫停、補充指示、繼續、停止（07 §4，#255、#259）。

- 啟動時（`restore`）：上次還在執行中的 Session 改成暫停，記得位置的卡片換成暫停卡片。
  不自動重跑：有副作用的工具可能被呼叫兩次（#253）。
- 「⏸ 暫停」→ `Agent.pause`，這一步做完後卡片變成暫停。
- 「💬 補充指示」→ Modal → 執行中的先暫停、等卡片停下，再帶著指示 `Agent.proceed`。
- 「▶ 繼續」→ `Agent.proceed`，在同一張卡片上接著畫；暫停時的「⏹ 停止」→ `Agent.cancel`。

只有提問者本人能按：`custom_id` 裡沒有提問者，從 DB 的 Session 讀（伺服器端檢查）。
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import discord
import structlog

from shield_ai.adapters.discord.branch import follow_custom_id
from shield_ai.adapters.discord.interactions import stop_custom_id
from shield_ai.adapters.discord.renderer import AnswerRenderer
from shield_ai.adapters.discord.task import (
    INSTRUCT,
    PAUSE,
    PROCEED,
    TASK_ENDED,
    InstructModal,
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
from shield_ai.storage.sessions import SessionRepo, StoredSession

log = structlog.get_logger(__name__)

STOPPED = "已停止"
BUSY = "這個任務正在處理上一個操作，請稍後再試。"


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

    async def _find(self, session_id: str) -> tuple[StoredSession | None, bool]:
        """(Session, 是不是執行中)；已經結束或過期時 Session 是 None。"""
        if (running := await self._sessions.peek_running(session_id)) is not None:
            return running, True
        paused = await self._sessions.peek_paused(session_id)
        if paused is None or paused.expires_at < datetime.now(UTC):
            return None, False
        return paused, False

    async def press(self, interaction: discord.Interaction, session_id: str, action: str) -> None:
        if interaction.message is None:
            await interaction.response.defer()
            return
        session, running = await self._find(session_id)
        if session is None:
            await interaction.response.send_message(TASK_ENDED, ephemeral=True)
            return
        if interaction.user.id != session.user_id:
            await interaction.response.send_message(task_not_owner(session.user_id), ephemeral=True)
            return
        if action == PAUSE:
            # 已經暫停（或剛好做完）時不用再做什麼；卡片會自己更新
            if running:
                await self._agent.pause(session_id)
            await interaction.response.defer()
            return
        if action == INSTRUCT:
            await interaction.response.send_modal(InstructModal(self._instruct(session_id)))
            return
        if running:  # 執行中的卡片不會有繼續 / 暫停時的停止鈕：舊卡片，當成已經結束
            await interaction.response.send_message(TASK_ENDED, ephemeral=True)
            return
        await self._once(interaction, session_id, session, action == PROCEED)

    def _instruct(self, session_id: str) -> Callable[[discord.Interaction, str], Awaitable[None]]:
        async def submit(interaction: discord.Interaction, instruction: str) -> None:
            await interaction.response.defer()
            message = interaction.message
            session, running = await self._find(session_id)
            if message is None or session is None or interaction.user.id != session.user_id:
                await interaction.followup.send(TASK_ENDED, ephemeral=True)
                return
            if running:
                # 做完目前這一步才停：等卡片停下來，再帶著指示接著做
                await self._agent.pause(session_id)
                await self._running.finished(session_id)
                if await self._sessions.peek_paused(session_id) is None:
                    # 暫停前就做完了（或失敗、被停止）
                    await interaction.followup.send(TASK_ENDED, ephemeral=True)
                    return
            await self._proceed(session_id, session.user_id, message, instruction)

        return submit

    async def _once(
        self,
        interaction: discord.Interaction,
        session_id: str,
        session: StoredSession,
        proceed: bool,
    ) -> None:
        """暫停卡片上的繼續 / 停止。連點兩下、或兩個人同時按：只處理第一次。"""
        assert interaction.message is not None
        # 檢查和加入之間不能有 await
        if session_id in self._pressed:
            await interaction.response.send_message(BUSY, ephemeral=True)
            return
        self._pressed.add(session_id)
        try:
            if not proceed:
                await self._agent.cancel(session_id)
                turn = load(session.state)
                plan = turn.plan if turn is not None else ()
                state = AnswerState(status=None, plan=plan, error=STOPPED)
                await interaction.response.edit_message(view=render_answer(state, ""))
                return
            await interaction.response.defer()
            await self._proceed(session_id, session.user_id, interaction.message)
        finally:
            self._pressed.discard(session_id)

    async def _proceed(
        self,
        session_id: str,
        owner_id: int,
        message: discord.Message,
        instruction: str | None = None,
    ) -> None:
        renderer = AnswerRenderer(
            ChannelSink(message.channel),
            stop_id=stop_custom_id(session_id, owner_id),
            follow_id=follow_custom_id(session_id, owner_id),
            asker=(session_id, owner_id),
            handles=[message],
        )
        renderer.state.task_id = session_id
        events = track_card(
            self._agent.proceed(session_id, instruction=instruction),
            renderer,
            self._sessions,
            session_id,
        )
        events = note_memories(events, renderer, self._writes, session_id, owner_id)
        with self._running.track(session_id):
            state = await run_card(self._agent, session_id, renderer, events)
        if state.deleted:
            await self._agent.cancel(session_id)
        if self._writes is not None and state.asking is None and not state.paused:
            self._writes.end(session_id)
