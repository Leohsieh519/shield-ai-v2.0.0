"""排程時間到自動跑一個回合，結果私訊本人（#586）。"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import discord

from shield_ai.agent.events import AgentEvent, TextDelta, TurnCompleted, TurnFailed
from shield_ai.agent.inbound import InboundMessage
from shield_ai.app.auto_run import HEADER_CHARS, AutoRun, header
from shield_ai.app.handler import RunningAnswers
from shield_ai.app.notify import Notifier
from shield_ai.app.tasks import STOPPED
from shield_ai.memory.profile import ProfileStore
from shield_ai.memory.writes import TurnWrites
from shield_ai.scheduler import Delivery
from shield_ai.storage.sessions import SessionRepo

DONE = [TextDelta("今天晴"), TurnCompleted("今天晴", model="m")]


class FakeDm:
    id = 77

    def __init__(self, fail: Exception | None = None) -> None:
        self.fail = fail
        self.views: list[Any] = []

    async def send(self, *, view: Any, allowed_mentions: Any) -> Any:
        if self.fail is not None:
            raise self.fail
        assert not allowed_mentions.users and not allowed_mentions.everyone
        self.views.append(view)
        return self

    # 送出的訊息也用同一個物件
    @property
    def channel(self) -> "FakeDm":
        return self

    async def edit(self, *, view: Any, **kwargs: Any) -> None:
        self.views.append(view)


class FakeAgent:
    def __init__(self, events: list[AgentEvent]) -> None:
        self.events = events
        self.inbound: list[InboundMessage] = []

    async def run_turn(
        self, inbound: InboundMessage, *, session_id: str
    ) -> AsyncIterator[AgentEvent]:
        self.inbound.append(inbound)
        for event in self.events:
            yield event

    async def cancel(self, session_id: str) -> None: ...


def auto_run(
    agent: FakeAgent, dm: FakeDm, profiles: ProfileStore, sessions: SessionRepo
) -> AutoRun:
    async def open_dm(user_id: int) -> Any:
        return dm

    notifier = Notifier(profiles, lambda _: dm, open_dm)  # type: ignore[arg-type,return-value]
    running = RunningAnswers(agent)  # type: ignore[arg-type]
    return AutoRun(agent, running, sessions, TurnWrites(), notifier)  # type: ignore[arg-type]


def texts(view: Any) -> list[str]:
    return [c.content for c in view.walk_children() if hasattr(c, "content")]


async def test_result_is_sent_to_dm(profile_store: ProfileStore, session_repo: SessionRepo) -> None:
    agent, dm = FakeAgent(DONE), FakeDm()
    result = await auto_run(agent, dm, profile_store, session_repo).run(1, "台中天氣", None)
    assert result is Delivery.SENT
    [inbound] = agent.inbound
    assert inbound.unattended and inbound.text == "台中天氣" and inbound.user.id == 1
    assert (inbound.scope.channel_id, inbound.scope.bot_dm) == (77, True)
    shown = texts(dm.views[-1])
    assert shown[0] == "-# 🗓 排程：台中天氣" and "今天晴" in shown


async def test_failure_is_shown_and_reported(
    profile_store: ProfileStore, session_repo: SessionRepo
) -> None:
    dm = FakeDm()
    run = auto_run(FakeAgent([TurnFailed("點數不夠")]), dm, profile_store, session_repo)
    assert await run.run(1, "x", None) is Delivery.ERROR
    assert "❌ 點數不夠" in texts(dm.views[-1])
    # 使用者自己按停止不算失敗
    run = auto_run(FakeAgent([TurnFailed(STOPPED)]), dm, profile_store, session_repo)
    assert await run.run(1, "x", None) is Delivery.SENT


async def test_model_is_not_called_when_dm_fails(
    profile_store: ProfileStore, session_repo: SessionRepo
) -> None:
    agent = FakeAgent(DONE)
    forbidden = discord.Forbidden(MagicMock(status=403), "closed")
    broken = discord.DiscordServerError(MagicMock(status=500), "x")
    for error, expected in ((forbidden, Delivery.REFUSED), (broken, Delivery.FAILED)):
        run = auto_run(agent, FakeDm(error), profile_store, session_repo)
        assert await run.run(1, "x", None) is expected
    await profile_store.update(1, allow_dm=False)
    run = auto_run(agent, FakeDm(), profile_store, session_repo)
    assert await run.run(1, "x", None) is Delivery.REFUSED
    assert agent.inbound == []


def test_header_is_one_short_line() -> None:
    planned = datetime(2026, 12, 24, tzinfo=UTC)
    assert header("第一行\n\n第二行", None) == "🗓 排程：第一行 第二行"
    assert len(header("字" * 500, None)) == HEADER_CHARS + len("🗓 排程：")
    assert f"<t:{int(planned.timestamp())}:f>" in header("x", planned)
