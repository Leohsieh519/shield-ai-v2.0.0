"""核准區塊的按鈕：允許一次、本任務都允許、拒絕（07 §7，#269）。

誰能按照伺服器的核准者設定（02 §3.3、#279）：觸發者本人（預設）、有指定角色的人、
只限 Developer；私訊與沒有設定的伺服器一律是觸發者本人。
要本人確認的工具（`ToolSpec.confirm`，#586）不看這個設定，只有觸發者能按。`custom_id` 裡沒有提問者，
從 DB 的等待狀態讀，在伺服器端檢查（不是只停用按鈕）。
先回應 interaction（3 秒期限）再呼叫 `Agent.approve`，在同一張卡片上接著畫。
過期的交給 Agent 判斷，卡片上顯示「已經逾時，操作沒有執行」。
"""

from collections.abc import Awaitable, Callable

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
from shield_ai.adapters.discord.server import ServerSettings
from shield_ai.agent.protocol import Agent, Decision
from shield_ai.agent.turn import assistant_of, load
from shield_ai.app.handler import (
    ButtonAccess,
    ChannelSink,
    RunningAnswers,
    finish_turn,
    note_memories,
    run_card,
    track_card,
)
from shield_ai.app.notify import Notifier
from shield_ai.control.access import Role
from shield_ai.inputs.attachments import Inputs
from shield_ai.memory.writes import TurnWrites
from shield_ai.storage.sessions import SessionRepo

ONLY_DEVELOPER = "只有 Developer 可以決定。"


def only_role(role_id: int) -> str:
    return f"只有有 <@&{role_id}> 角色的人可以決定。"


class Approvers:
    """按下核准卡的人能不能決定；回傳拒絕的提示，可以決定時是 None。"""

    def __init__(self, servers: ServerSettings, role_of: Callable[[int], Awaitable[Role]]) -> None:
        self._servers = servers
        self._role_of = role_of

    async def refusal(self, interaction: discord.Interaction, owner_id: int) -> str | None:
        user = interaction.user
        guild_id = interaction.guild_id
        approver, role_id = (
            ("self", None) if guild_id is None else await self._servers.approver(guild_id)
        )
        if approver == "developer":
            return None if await self._role_of(user.id) == Role.DEVELOPER else ONLY_DEVELOPER
        if approver == "role" and role_id is not None:
            roles = getattr(user, "roles", [])
            return None if any(r.id == role_id for r in roles) else only_role(role_id)
        return None if user.id == owner_id else approval_not_owner(owner_id)


DECIDED = {"once": "✔ 允許一次", "session": "✔ 本任務都允許", "deny": "✖ 已拒絕"}
"""決定後卡片最上面的一行紀錄。"""
CONFIRMED = {**DECIDED, "once": "✔ 已確認", "deny": "✖ 已取消"}


class PendingApprovals:
    def __init__(
        self,
        agent: Agent,
        sessions: SessionRepo,
        running: RunningAnswers,
        writes: TurnWrites | None = None,
        approvers: Approvers | None = None,
        notifier: Notifier | None = None,
        inputs: Inputs | None = None,
        access: ButtonAccess | None = None,
    ) -> None:
        self._agent = agent
        self._approvers = approvers
        self._sessions = sessions
        self._running = running
        self._writes = writes
        self._notifier = notifier
        self._inputs = inputs
        self._access = access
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
        if self._approvers is not None and not turn.approval_personal:
            refusal = await self._approvers.refusal(interaction, stored.user_id)
        elif interaction.user.id != stored.user_id:
            refusal = approval_not_owner(stored.user_id)
        else:
            refusal = None
        if refusal is None and self._access is not None:
            refusal = await self._access.refusal(interaction, stored.user_id)
        if refusal is not None:
            await interaction.response.send_message(refusal, ephemeral=True)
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
                else InteractionSink(interaction, original=message, owner_id=stored.user_id)
            )
            owner_id = stored.user_id
            title, assistant = assistant_of(turn)
            renderer = AnswerRenderer(
                sink,
                stop_id=stop_custom_id(session_id, owner_id),
                follow_id=follow_custom_id(session_id, owner_id, assistant),
                asker=(session_id, owner_id),
                handles=[message],
                assistant=title,
                answered=(CONFIRMED if turn.approval_personal else DECIDED)[decision],
            )
            if isinstance(sink, ChannelSink):
                renderer.state.task_id = session_id
            elif self._notifier is not None:
                sink.allow_dm = await self._notifier.allows_dm(owner_id)
            renderer.state.plan = turn.plan
            self._running.restore(session_id, renderer.state)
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
        finally:
            self._pressed.discard(session_id)
