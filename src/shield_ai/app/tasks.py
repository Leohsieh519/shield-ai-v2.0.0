"""任務卡的控制鈕：暫停、補充指示、繼續、停止（07 §4，#255、#259）。

- 啟動時（`restore`）：上次還在執行中的 Session 改成暫停，記得位置的卡片換成暫停卡片。
  不自動重跑：有副作用的工具可能被呼叫兩次（#253）。
- 「⏸ 暫停」→ `Agent.pause`，這一步做完後卡片變成暫停。
- 「💬 補充指示」→ Modal → 執行中的先暫停、等卡片停下，再帶著指示 `Agent.proceed`。
- 「▶ 繼續」→ `Agent.proceed`，在同一張卡片上接著畫；暫停時的「⏹ 停止」→ `Agent.cancel`。
- `/任務` 面板（#290）：列出這個人進行中的任務；面板上的「⏹ 停止」重新讀 DB 確認狀態與本人，
  執行中的照回答卡的停止按鈕處理（卡片自己更新），其他狀態取消後把記得位置的卡片改成已停止。

只有提問者本人能按：`custom_id` 裡沒有提問者，從 DB 的 Session 讀（伺服器端檢查）。
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

import discord
import structlog

from shield_ai.adapters.discord.branch import follow_custom_id
from shield_ai.adapters.discord.errors import DISCORD_ERRORS, reason
from shield_ai.adapters.discord.interactions import stop_custom_id
from shield_ai.adapters.discord.quote import own_words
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
from shield_ai.adapters.discord.tasks_panel import TaskRow
from shield_ai.adapters.discord.ui.cards.answer import AnswerState, render_answer
from shield_ai.adapters.discord.ui.cards.task_controls import USER_PAUSED
from shield_ai.agent.loop import PAUSED_TTL
from shield_ai.agent.protocol import Agent
from shield_ai.agent.turn import assistant_of, load
from shield_ai.app.handler import (
    ButtonAccess,
    ChannelLookup,
    ChannelSink,
    RunningAnswers,
    finish_turn,
    note_memories,
    run_card,
    track_card,
)
from shield_ai.app.notify import Notifier
from shield_ai.inputs.attachments import Inputs
from shield_ai.memory.writes import TurnWrites
from shield_ai.storage.sessions import RUNNING, SessionRepo, StoredSession, TaskRecord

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
        notifier: Notifier | None = None,
        inputs: Inputs | None = None,
        access: ButtonAccess | None = None,
    ) -> None:
        self._agent = agent
        self._sessions = sessions
        self._running = running
        self._channel = channel
        self._writes = writes
        self._notifier = notifier
        self._inputs = inputs
        self._access = access
        self._pressed: set[str] = set()
        self._instructing: set[str] = set()
        """有補充指示正在等這一步做完的 Session。"""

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
            plan = turn.plan if turn is not None else ()
            view = render_paused(session.session_id, plan, assistant=assistant_of(turn)[0])
            channel = self._channel(session.card_channel_id)
            try:
                await channel.get_partial_message(session.card_message_id).edit(view=view)  # type: ignore[attr-defined]
            except DISCORD_ERRORS as exc:
                # 卡片被刪掉、或沒有權限了：使用者沒辦法按繼續，等過期
                log.warning("paused_card_edit_failed", status=reason(exc))

    async def listed(self, user_id: int, bot_dm: bool) -> list[TaskRow]:
        """`/任務` 的清單。和 bot 私訊裡的任務，在私訊以外不顯示問題（10 §6.1）。"""
        records = await self._sessions.list_user(user_id, datetime.now(UTC))
        return [_row(record, bot_dm) for record in records]

    async def stop_listed(self, user_id: int, session_id: str) -> bool:
        """`/任務` 面板的停止：不是本人、已經結束、或正在處理別的操作時回傳 False。"""
        record = await self._sessions.find(session_id, datetime.now(UTC))
        if record is None or record.user_id != user_id:
            return False
        if record.status == RUNNING:
            # 和回答卡的「⏹ 停止」一樣：停在下一個檢查點，卡片自己更新成已停止
            return await self._running.stop(session_id)
        # 檢查和加入之間不能有 await（和卡片上的繼續 / 停止共用，避免同時處理）
        if session_id in self._pressed:
            return False
        self._pressed.add(session_id)
        try:
            await self._agent.cancel(session_id)
            await self._mark_stopped(record)
        finally:
            self._pressed.discard(session_id)
        return True

    async def stop_running(self, user_id: int) -> None:
        """停止這位使用者進行中的回答並等卡片停下來（「刪除我的所有資料」之前）。"""
        records = await self._sessions.list_user(user_id, datetime.now(UTC))
        ids = [r.session_id for r in records if r.status == RUNNING]
        for session_id in ids:
            await self._running.stop(session_id)
        for session_id in ids:
            await self._running.finished(session_id)

    async def _mark_stopped(self, record: TaskRecord) -> None:
        if record.card_channel_id is None or record.card_message_id is None:
            return
        turn = load(record.state)
        plan = turn.plan if turn else ()
        state = AnswerState(status=None, plan=plan, error=STOPPED, assistant=assistant_of(turn)[0])
        channel = self._channel(record.card_channel_id)
        try:
            await channel.get_partial_message(record.card_message_id).edit(  # type: ignore[attr-defined]
                view=render_answer(state, "")
            )
        except DISCORD_ERRORS as exc:
            # 卡片被刪掉、或沒有權限了：任務已經停了，只是卡片沒更新
            log.warning("stopped_card_edit_failed", status=reason(exc))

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
        # 暫停、停止不擋：緊急停止時更要能停下來
        if action in (PROCEED, INSTRUCT) and (refusal := await self._refusal(interaction, session)):
            await interaction.response.send_message(refusal, ephemeral=True)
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

    async def _refusal(
        self, interaction: discord.Interaction, session: StoredSession
    ) -> str | None:
        if self._access is None:
            return None
        return await self._access.refusal(interaction, session.user_id)

    def _instruct(self, session_id: str) -> Callable[[discord.Interaction, str], Awaitable[None]]:
        async def submit(interaction: discord.Interaction, instruction: str) -> None:
            await interaction.response.defer()
            message = interaction.message
            session, running = await self._find(session_id)
            if message is None or session is None or interaction.user.id != session.user_id:
                await interaction.followup.send(TASK_ENDED, ephemeral=True)
                return
            # 打字的這段時間裡可能開了緊急停止或被封鎖
            if refusal := await self._refusal(interaction, session):
                await interaction.followup.send(refusal, ephemeral=True)
                return
            # 前一個補充指示還在等這一步做完：檢查和加入之間不能有 await
            if session_id in self._instructing:
                await interaction.followup.send(BUSY, ephemeral=True)
                return
            if running:
                # 做完目前這一步才停：等卡片停下來，再帶著指示接著做
                self._instructing.add(session_id)
                try:
                    await self._agent.pause(session_id)
                    await self._running.finished(session_id)
                    session = await self._sessions.peek_paused(session_id)
                finally:
                    self._instructing.discard(session_id)
                if session is None:
                    # 暫停前就做完了（或失敗、被停止）
                    await interaction.followup.send(TASK_ENDED, ephemeral=True)
                    return
            # 已經有人按了繼續（例如它的補充指示還在審查）：再畫一次會蓋掉那張卡片
            if self._running.active(session_id):
                await interaction.followup.send(BUSY, ephemeral=True)
                return
            await self._proceed(session_id, session, message, instruction)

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
        # 檢查和加入之間不能有 await。停止不看 `active`：隨時都要能停下來
        if session_id in self._pressed or (proceed and self._running.active(session_id)):
            await interaction.response.send_message(BUSY, ephemeral=True)
            return
        self._pressed.add(session_id)
        try:
            if not proceed:
                await self._agent.cancel(session_id)
                turn = load(session.state)
                plan = turn.plan if turn is not None else ()
                state = AnswerState(
                    status=None, plan=plan, error=STOPPED, assistant=assistant_of(turn)[0]
                )
                await interaction.response.edit_message(view=render_answer(state, ""))
                return
            await interaction.response.defer()
            await self._proceed(session_id, session, interaction.message)
        finally:
            self._pressed.discard(session_id)

    async def _proceed(
        self,
        session_id: str,
        session: StoredSession,
        message: discord.Message,
        instruction: str | None = None,
    ) -> None:
        owner_id = session.user_id
        turn = load(session.state)
        title, assistant = assistant_of(turn)
        renderer = AnswerRenderer(
            ChannelSink(message.channel),
            stop_id=stop_custom_id(session_id, owner_id),
            follow_id=follow_custom_id(session_id, owner_id, assistant),
            asker=(session_id, owner_id),
            handles=[message],
            assistant=title,
        )
        renderer.state.task_id = session_id
        renderer.state.plan = turn.plan if turn is not None else ()
        self._running.restore(session_id, renderer.state)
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
        if state.error is not None and (await self._find(session_id))[0] is not None:
            # 補充指示沒通過審查：任務還是暫停（可以再試），卡片要留著「繼續」「停止」（#366）
            state.paused, state.status, state.error = True, f"❌ {state.error}\n{USER_PAUSED}", None
            try:
                await message.edit(view=render_answer(state, ""))
            except DISCORD_ERRORS as exc:
                log.warning("paused_card_edit_failed", status=reason(exc))
        await finish_turn(
            session_id,
            owner_id,
            renderer,
            self._running,
            place=message.channel.id,
            inputs=self._inputs,
            writes=self._writes,
            notifier=self._notifier,
        )


def _row(record: TaskRecord, bot_dm: bool) -> TaskRow:
    turn = load(record.state)
    question: str | None = own_words(turn.inbound.text) if turn is not None else ""
    if turn is not None and turn.inbound.scope.bot_dm and not bot_dm:
        question = None
    url = None
    if record.card_channel_id is not None and record.card_message_id is not None:
        guild = record.guild_id or "@me"
        url = f"https://discord.com/channels/{guild}/{record.card_channel_id}/{record.card_message_id}"
    return TaskRow(record.session_id, record.status, question, record.created_at, url)
