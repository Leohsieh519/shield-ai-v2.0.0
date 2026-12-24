"""核准區塊的按鈕（07 §7，#269）：只有提問者本人能決定、在同一張卡片上接著畫。"""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from shield_ai.adapters.discord.approval import (
    APPROVAL_BUSY,
    APPROVAL_ENDED,
    approval_not_owner,
)
from shield_ai.adapters.discord.server import ServerSettings
from shield_ai.adapters.discord.ui.cards.answer import AnswerState
from shield_ai.agent.events import (
    AgentEvent,
    ApprovalRequested,
    FileProduced,
    PlanItem,
    TextDelta,
    TurnCompleted,
)
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.agent.protocol import Decision
from shield_ai.agent.turn import Turn, dump
from shield_ai.app.approvals import ONLY_DEVELOPER, Approvers, PendingApprovals, only_role
from shield_ai.app.handler import RunningAnswers
from shield_ai.control.access import Role
from shield_ai.storage.guild_settings import GuildSettingsRepo
from shield_ai.storage.sessions import APPROVAL, SessionRepo
from shield_ai.tools.base import Risk


def kept_files(running: RunningAnswers) -> tuple[FileProduced, ...]:
    state = AnswerState()
    running.restore("s1", state)
    return state.files


INBOUND = InboundMessage("discord", UserRef(1, "Leo"), Scope(channel_id=10), "跑一下")


class FakeMessage:
    def __init__(self) -> None:
        self.channel = MagicMock(id=10)
        self.id = 99
        self.views: list[Any] = []

    async def edit(self, *, view: Any, **kwargs: Any) -> None:
        self.views.append(view)


class FakeAgent:
    def __init__(self, repo: SessionRepo) -> None:
        self.repo = repo
        self.approved: list[tuple[str, str, Decision]] = []
        self.gate: asyncio.Event | None = None
        self.started = asyncio.Event()

    async def _approve(
        self, session_id: str, call_id: str, decision: Decision
    ) -> AsyncIterator[AgentEvent]:
        self.approved.append((session_id, call_id, decision))
        await self.repo.take_approval(session_id)
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        yield TextDelta("好了")
        yield TurnCompleted(text="好了", model="m")

    def approve(
        self, session_id: str, call_id: str, decision: Decision
    ) -> AsyncIterator[AgentEvent]:
        return self._approve(session_id, call_id, decision)

    async def cancel(self, session_id: str) -> None:
        pass


async def save_approval(
    repo: SessionRepo,
    session_id: str = "s1",
    plan: tuple[PlanItem, ...] = (),
    *,
    personal: bool = False,
) -> None:
    turn = Turn(INBOUND, [], None, approval_call_id="c1", approval_personal=personal, plan=plan)
    now = datetime.now(UTC)
    await repo.save(
        session_id,
        status=APPROVAL,
        user_id=1,
        guild_id=None,
        place_id=10,
        state=dump(turn),
        now=now,
        expires_at=now + timedelta(minutes=30),
    )


async def _noop(*args: Any, **kwargs: Any) -> None:
    return None


def press(user_id: int, message: FakeMessage) -> Any:
    interaction = MagicMock()
    interaction.user.id = user_id
    interaction.message = message
    for name in ("send_message", "defer"):
        setattr(interaction.response, name, MagicMock(side_effect=_noop))
    return interaction


def approvals(repo: SessionRepo, agent: FakeAgent) -> PendingApprovals:
    return PendingApprovals(agent, repo, RunningAnswers(agent))  # type: ignore[arg-type]


class FakeNotifier:
    def __init__(self) -> None:
        self.done: list[tuple[int, int]] = []

    async def allows_dm(self, user_id: int) -> bool:
        return False

    async def task_done(self, user_id: int, place_id: int, card: Any) -> None:
        self.done.append((user_id, place_id))


def _texts(view: Any) -> list[str]:
    return [c.content for c in view.walk_children() if hasattr(c, "content")]


async def test_owner_decides_on_same_card(session_repo: SessionRepo) -> None:
    agent = FakeAgent(session_repo)
    await save_approval(session_repo)
    message = FakeMessage()
    interaction = press(1, message)
    await approvals(session_repo, agent).press(interaction, "s1", "session")
    # 呼叫 Agent 之前先回應 interaction；等待的呼叫從 DB 讀
    interaction.response.defer.assert_called_once()
    assert agent.approved == [("s1", "c1", "session")]
    assert _texts(message.views[-1])[:2] == ["-# ✔ 本任務都允許", "好了"]


async def test_others_and_ended_are_refused(session_repo: SessionRepo) -> None:
    agent = FakeAgent(session_repo)
    await save_approval(session_repo)
    handler = approvals(session_repo, agent)

    other = press(2, FakeMessage())
    await handler.press(other, "s1", "once")
    other.response.send_message.assert_called_once_with(approval_not_owner(1), ephemeral=True)

    ended = press(1, FakeMessage())
    await handler.press(ended, "nope", "once")
    ended.response.send_message.assert_called_once_with(APPROVAL_ENDED, ephemeral=True)
    assert agent.approved == []


async def test_second_press_while_deciding_is_busy(session_repo: SessionRepo) -> None:
    agent = FakeAgent(session_repo)
    agent.gate = asyncio.Event()
    await save_approval(session_repo)
    handler = approvals(session_repo, agent)
    first = asyncio.create_task(handler.press(press(1, FakeMessage()), "s1", "once"))
    await agent.started.wait()
    await save_approval(session_repo)  # 模擬 Agent 還沒取走等待紀錄前的第二次點擊
    second = press(1, FakeMessage())
    await handler.press(second, "s1", "deny")
    second.response.send_message.assert_called_once_with(APPROVAL_BUSY, ephemeral=True)
    agent.gate.set()
    await first
    assert agent.approved == [("s1", "c1", "once")]


GUILD = 30


def press_in_guild(user_id: int, roles: tuple[int, ...] = ()) -> Any:
    interaction = press(user_id, FakeMessage())
    interaction.guild_id = GUILD
    interaction.user.roles = [MagicMock(id=r) for r in roles]
    return interaction


async def _role_of(user_id: int) -> Role:
    return Role.DEVELOPER if user_id == 9 else Role.USER


async def test_approver_rules_are_checked_on_server(
    session_repo: SessionRepo, db_sessions: Any
) -> None:
    """伺服器設定的核准者：角色 / Developer；提問者本人沒有角色也不能自己核准（#279）。"""
    servers = ServerSettings(GuildSettingsRepo(db_sessions))
    agent = FakeAgent(session_repo)
    await save_approval(session_repo)
    handler = PendingApprovals(
        agent,  # type: ignore[arg-type]
        session_repo,
        RunningAnswers(agent),  # type: ignore[arg-type]
        approvers=Approvers(servers, _role_of),
    )

    await servers.set_approver(GUILD, "role", 77, actor_id=5)
    owner = press_in_guild(1)
    await handler.press(owner, "s1", "once")
    owner.response.send_message.assert_called_once_with(only_role(77), ephemeral=True)

    await servers.set_approver(GUILD, "developer", None, actor_id=5)
    member = press_in_guild(2, roles=(77,))
    await handler.press(member, "s1", "once")
    member.response.send_message.assert_called_once_with(ONLY_DEVELOPER, ephemeral=True)
    assert agent.approved == []

    developer = press_in_guild(9)
    await handler.press(developer, "s1", "once")
    developer.response.defer.assert_called_once()
    assert agent.approved == [("s1", "c1", "once")]


async def test_personal_confirmation_ignores_server_approver(
    session_repo: SessionRepo, db_sessions: Any
) -> None:
    """要本人確認的（#586）：伺服器設定的核准者不能替別人確認，本人不用是核准者。"""
    servers = ServerSettings(GuildSettingsRepo(db_sessions))
    await servers.set_approver(GUILD, "developer", None, actor_id=5)
    agent = FakeAgent(session_repo)
    await save_approval(session_repo, personal=True)
    handler = PendingApprovals(
        agent,  # type: ignore[arg-type]
        session_repo,
        RunningAnswers(agent),  # type: ignore[arg-type]
        approvers=Approvers(servers, _role_of),
    )
    developer = press_in_guild(9)
    await handler.press(developer, "s1", "once")
    developer.response.send_message.assert_called_once_with(approval_not_owner(1), ephemeral=True)
    assert agent.approved == []
    owner = press_in_guild(1)
    await handler.press(owner, "s1", "once")
    assert agent.approved == [("s1", "c1", "once")]
    assert _texts(owner.message.views[-1])[0] == "-# ✔ 已確認"


async def test_role_member_can_approve(session_repo: SessionRepo, db_sessions: Any) -> None:
    servers = ServerSettings(GuildSettingsRepo(db_sessions))
    await servers.set_approver(GUILD, "role", 77, actor_id=5)
    approvers = Approvers(servers, _role_of)
    assert await approvers.refusal(press_in_guild(2, roles=(77,)), owner_id=1) is None
    assert await approvers.refusal(press_in_guild(2, roles=(78,)), owner_id=1) == only_role(77)


async def test_dm_and_unset_guild_are_owner_only(db_sessions: Any) -> None:
    servers = ServerSettings(GuildSettingsRepo(db_sessions))
    await servers.set_approver(GUILD, "developer", None, actor_id=5)
    approvers = Approvers(servers, _role_of)
    dm = press(9, FakeMessage())
    dm.guild_id = None
    # 私訊：設定是 Developer 的伺服器也不影響，只有提問者本人
    assert await approvers.refusal(dm, owner_id=1) == approval_not_owner(1)
    other_guild = press_in_guild(1)
    other_guild.guild_id = 31
    assert await approvers.refusal(other_guild, owner_id=1) is None


async def test_continues_with_plan_and_files_and_finishes(session_repo: SessionRepo) -> None:
    # 停下來之前的計畫與產生的圖片要還在；做完後通知、丟掉附件（#357）
    image = FileProduced("cat.png", url="https://cdn.example.com/cat.png")
    agent = FakeAgent(session_repo)
    running = RunningAnswers(agent)  # type: ignore[arg-type]
    notifier, inputs = FakeNotifier(), MagicMock()
    handler = PendingApprovals(
        agent,  # type: ignore[arg-type]
        session_repo,
        running,
        notifier=notifier,  # type: ignore[arg-type]
        inputs=inputs,
    )
    running.keep("s1", AnswerState(files=(image,)))
    await save_approval(session_repo, plan=(PlanItem("畫貓", "done"),))
    message = FakeMessage()
    await handler.press(press(1, message), "s1", "once")
    final = json.dumps(message.views[-1].to_components(), ensure_ascii=False)
    assert "### ✅ 完成" in final and "https://cdn.example.com/cat.png" in final
    assert notifier.done == [(1, 10)]
    inputs.drop.assert_called_once_with("s1")
    assert kept_files(running) == ()


async def test_waiting_again_keeps_files_and_inputs(session_repo: SessionRepo) -> None:
    image = FileProduced("cat.png", url="https://cdn.example.com/cat.png")

    class AsksAgain(FakeAgent):
        async def _approve(
            self, session_id: str, call_id: str, decision: Decision
        ) -> AsyncIterator[AgentEvent]:
            yield image
            yield ApprovalRequested("c2", "danger", "{}", Risk.DANGEROUS, "")

    agent = AsksAgain(session_repo)
    running = RunningAnswers(agent)  # type: ignore[arg-type]
    inputs = MagicMock()
    handler = PendingApprovals(agent, session_repo, running, inputs=inputs)  # type: ignore[arg-type]
    await save_approval(session_repo)
    await handler.press(press(1, FakeMessage()), "s1", "once")
    inputs.drop.assert_not_called()
    assert kept_files(running) == (image,)


async def test_blocked_user_cannot_approve(session_repo: SessionRepo) -> None:
    # 緊急停止、被封鎖時不接著做；核准保留，恢復後可以再按（#360）
    agent = FakeAgent(session_repo)
    access = MagicMock()
    access.refusal = AsyncMock(return_value="維護中")
    handler = PendingApprovals(agent, session_repo, RunningAnswers(agent), access=access)  # type: ignore[arg-type]
    await save_approval(session_repo)
    interaction = press(1, FakeMessage())
    await handler.press(interaction, "s1", "once")
    interaction.response.send_message.assert_called_once_with("維護中", ephemeral=True)
    assert agent.approved == []
    assert await session_repo.peek_approval("s1") is not None
