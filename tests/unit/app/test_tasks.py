"""bot 重啟後暫停的任務：記下卡片、啟動時改成暫停、繼續 / 停止（#255）。"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord

from shield_ai.adapters.discord.branch import CardBranch, with_card
from shield_ai.adapters.discord.quote import Quote, with_quote
from shield_ai.adapters.discord.task import (
    INSTRUCT,
    PAUSE,
    PROCEED,
    STOP,
    TASK_ENDED,
    InstructModal,
    task_not_owner,
)
from shield_ai.adapters.discord.ui.cards.answer import AnswerState
from shield_ai.agent.events import (
    AgentEvent,
    FileProduced,
    PlanItem,
    TextDelta,
    TurnCompleted,
    TurnFailed,
)
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.agent.protocol import Answers
from shield_ai.agent.turn import Turn, dump
from shield_ai.app.handler import RunningAnswers, make_inbound_handler
from shield_ai.app.tasks import BUSY, STOPPED, PausedTasks
from shield_ai.storage.sessions import APPROVAL, PAUSED, RUNNING, WAITING, SessionRepo


def kept_files(running: RunningAnswers) -> tuple[FileProduced, ...]:
    state = AnswerState()
    running.restore("s1", state)
    return state.files


INBOUND = InboundMessage("discord", UserRef(1, "Leo"), Scope(channel_id=10), "整理報告")
PLAN = (PlanItem("查資料", "done"), PlanItem("寫報告", "in_progress"))


class FakeMessage:
    def __init__(self, channel: "FakeChannel", message_id: int = 99) -> None:
        self.channel = channel
        self.id = message_id
        self.views: list[Any] = []

    async def edit(self, *, view: Any) -> None:
        if self.channel.error is not None:
            raise self.channel.error
        self.views.append(view)


class FakeChannel:
    def __init__(self, channel_id: int = 10, *, error: Exception | None = None) -> None:
        self.id = channel_id
        self.error = error
        self.messages: dict[int, FakeMessage] = {}

    async def send(self, content: str | None = None, **kwargs: Any) -> FakeMessage:
        return self.get_partial_message(99)

    def get_partial_message(self, message_id: int) -> FakeMessage:
        return self.messages.setdefault(message_id, FakeMessage(self, message_id))


async def save_running(repo: SessionRepo, session_id: str, *, user_id: int = 1) -> None:
    turn = Turn(INBOUND, [], None, plan=PLAN)
    now = datetime.now(UTC)
    await repo.save(
        session_id,
        status=RUNNING,
        user_id=user_id,
        guild_id=None,
        place_id=10,
        state=dump(turn),
        now=now,
        expires_at=now + timedelta(hours=24),
    )


class FakeAgent:
    """`run_turn` 和真的 Agent 一樣先存執行中的紀錄再吐事件；結束後故意不刪（模擬重啟）。"""

    def __init__(self, repo: SessionRepo, events: list[AgentEvent]) -> None:
        self.repo = repo
        self.events = events
        self.proceeded: list[str] = []
        self.instructions: list[str | None] = []
        self.paused: list[str] = []
        self.pause_requested = asyncio.Event()
        self.cancelled: list[str] = []

    async def run_turn(
        self, inbound: InboundMessage, *, session_id: str
    ) -> AsyncIterator[AgentEvent]:
        await save_running(self.repo, session_id)
        for event in self.events:
            yield event

    def resume(self, session_id: str, answers: Answers) -> AsyncIterator[AgentEvent]:
        raise NotImplementedError

    async def pause(self, session_id: str) -> None:
        self.paused.append(session_id)
        self.pause_requested.set()

    async def _proceed(self, session_id: str, instruction: str | None) -> AsyncIterator[AgentEvent]:
        self.proceeded.append(session_id)
        self.instructions.append(instruction)
        await self.repo.take_paused(session_id)
        for event in self.events:
            await asyncio.sleep(0)
            yield event

    def proceed(
        self, session_id: str, *, instruction: str | None = None
    ) -> AsyncIterator[AgentEvent]:
        return self._proceed(session_id, instruction)

    async def cancel(self, session_id: str) -> None:
        self.cancelled.append(session_id)
        await self.repo.delete(session_id)


def answer() -> list[AgentEvent]:
    return [TextDelta("好"), TurnCompleted(text="好", model="m")]


async def test_channel_card_position_is_recorded(session_repo: SessionRepo) -> None:
    channel = FakeChannel()
    agent = FakeAgent(session_repo, answer())
    handle = make_inbound_handler(
        agent,  # type: ignore[arg-type]
        lambda *_: None,  # type: ignore[arg-type,return-value]
        lambda _: channel,  # type: ignore[arg-type,return-value]
        RunningAnswers(agent),  # type: ignore[arg-type]
        sessions=session_repo,
    )
    await handle(INBOUND)
    now = datetime.now(UTC)
    [paused] = await session_repo.pause_running(now, now)
    assert (paused.card_channel_id, paused.card_message_id) == (10, 99)


def press_interaction(user_id: int, message: FakeMessage) -> Any:
    interaction = MagicMock()
    interaction.user.id = user_id
    interaction.message = message
    interaction.response = MagicMock()
    for name in ("send_message", "defer", "edit_message", "send_modal"):
        setattr(interaction.response, name, MagicMock(side_effect=_noop))
    return interaction


async def _noop(*args: Any, **kwargs: Any) -> None:
    return None


def tasks(repo: SessionRepo, agent: FakeAgent, channels: dict[int, FakeChannel]) -> PausedTasks:
    return PausedTasks(agent, repo, RunningAnswers(agent), channels.__getitem__)  # type: ignore[arg-type]


async def test_restart_turns_cards_into_paused(session_repo: SessionRepo) -> None:
    missing = discord.NotFound(MagicMock(status=404, reason="x"), "Unknown Message")
    channels = {
        10: FakeChannel(10),
        20: FakeChannel(20, error=missing),
        30: FakeChannel(30, error=aiohttp.ServerDisconnectedError()),
    }
    # 卡片被刪掉了、或剛好斷線：記日誌，不影響後面的卡片
    await save_running(session_repo, "gone")
    await session_repo.set_card("gone", 20, 5)
    await save_running(session_repo, "offline")
    await session_repo.set_card("offline", 30, 6)
    await save_running(session_repo, "s1")
    await session_repo.set_card("s1", 10, 99)
    await save_running(session_repo, "nocard")  # 寫在 interaction 回覆上的：沒有位置可改

    await tasks(session_repo, FakeAgent(session_repo, []), channels).restore()

    [view] = channels[10].messages[99].views
    ids = [c.custom_id for c in view.walk_children() if isinstance(c, discord.ui.Button)]
    assert ids == ["sa:1:task:s1:proceed", "sa:1:task:s1:stop"]
    assert await session_repo.peek_paused("nocard") is not None


async def test_owner_proceeds_on_same_card(session_repo: SessionRepo) -> None:
    channel = FakeChannel()
    agent = FakeAgent(session_repo, answer())
    paused = tasks(session_repo, agent, {10: channel})
    await save_running(session_repo, "s1")
    await paused.restore()
    message = channel.get_partial_message(99)

    interaction = press_interaction(1, message)
    await paused.press(interaction, "s1", PROCEED)

    assert agent.proceeded == ["s1"]
    interaction.response.defer.assert_called_once()
    assert message.views  # 在同一張卡片上接著畫，沒有另外發訊息


async def test_others_and_ended_tasks_are_refused(session_repo: SessionRepo) -> None:
    channel = FakeChannel()
    agent = FakeAgent(session_repo, answer())
    paused = tasks(session_repo, agent, {10: channel})
    await save_running(session_repo, "s1")
    await paused.restore()
    message = channel.get_partial_message(99)

    other = press_interaction(2, message)
    await paused.press(other, "s1", PROCEED)
    other.response.send_message.assert_called_once_with(task_not_owner(1), ephemeral=True)

    ended = press_interaction(1, message)
    await paused.press(ended, "nope", PROCEED)
    ended.response.send_message.assert_called_once_with(TASK_ENDED, ephemeral=True)
    assert agent.proceeded == [] and agent.cancelled == []


async def test_owner_stops_paused_task(session_repo: SessionRepo) -> None:
    channel = FakeChannel()
    agent = FakeAgent(session_repo, [])
    paused = tasks(session_repo, agent, {10: channel})
    await save_running(session_repo, "s1")
    await paused.restore()

    interaction = press_interaction(1, channel.get_partial_message(99))
    await paused.press(interaction, "s1", STOP)

    assert agent.cancelled == ["s1"]
    view = interaction.response.edit_message.call_args.kwargs["view"]
    texts = [c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)]
    assert f"❌ {STOPPED}" in texts
    assert await session_repo.peek_paused("s1") is None


async def test_owner_pauses_running_task(session_repo: SessionRepo) -> None:
    channel = FakeChannel()
    agent = FakeAgent(session_repo, [])
    await save_running(session_repo, "s1")
    paused = tasks(session_repo, agent, {10: channel})

    other = press_interaction(2, channel.get_partial_message(99))
    await paused.press(other, "s1", PAUSE)
    other.response.send_message.assert_called_once_with(task_not_owner(1), ephemeral=True)
    assert agent.paused == []  # 伺服器端拒絕，不只是按鈕停用

    owner = press_interaction(1, channel.get_partial_message(99))
    await paused.press(owner, "s1", PAUSE)
    assert agent.paused == ["s1"]
    owner.response.defer.assert_called_once()


async def test_instruction_while_running_waits_for_pause(session_repo: SessionRepo) -> None:
    channel = FakeChannel()
    agent = FakeAgent(session_repo, answer())
    running = RunningAnswers(agent)  # type: ignore[arg-type]
    paused = PausedTasks(agent, session_repo, running, {10: channel}.__getitem__)  # type: ignore[arg-type]
    await save_running(session_repo, "s1")
    message = channel.get_partial_message(99)

    opened = press_interaction(1, message)
    await paused.press(opened, "s1", INSTRUCT)
    modal = opened.response.send_modal.call_args.args[0]
    assert isinstance(modal, InstructModal)

    async def card_stops_after_pause() -> None:
        # 模擬執行中的回合：收到暫停後存成 paused，卡片畫完
        with running.track("s1"):
            await agent.pause_requested.wait()
            now = datetime.now(UTC)
            await session_repo.pause_running(now, now + timedelta(hours=1))

    turn = asyncio.create_task(card_stops_after_pause())
    await asyncio.sleep(0)
    modal.input._value = "改查台北"
    await modal.on_submit(press_interaction(1, message))
    await turn
    assert agent.paused == ["s1"]
    assert agent.instructions == ["改查台北"]
    assert message.views  # 在同一張卡片上接著畫


async def test_second_instruction_while_waiting_is_refused(session_repo: SessionRepo) -> None:
    # 這一步還沒做完時又送出第二個補充指示：不能在同一張卡片上接著做兩次
    channel = FakeChannel()
    agent = FakeAgent(session_repo, answer())
    running = RunningAnswers(agent)  # type: ignore[arg-type]
    paused = PausedTasks(agent, session_repo, running, {10: channel}.__getitem__)  # type: ignore[arg-type]
    await save_running(session_repo, "s1")
    message = channel.get_partial_message(99)
    opened = press_interaction(1, message)
    await paused.press(opened, "s1", INSTRUCT)
    submit = opened.response.send_modal.call_args.args[0]._submit
    second = press_interaction(1, message)
    second.followup.send = AsyncMock()

    with running.track("s1"):
        first = asyncio.create_task(submit(press_interaction(1, message), "改查台北"))
        await agent.pause_requested.wait()
        again = asyncio.create_task(submit(second, "改成英文"))
        await asyncio.wait({again}, timeout=1)  # 被拒絕的馬上回覆，不等卡片停下來
        now = datetime.now(UTC)
        await session_repo.pause_running(now, now + timedelta(hours=1))
    await asyncio.gather(first, again)
    assert agent.instructions == ["改查台北"]
    second.followup.send.assert_awaited_once_with(BUSY, ephemeral=True)


async def test_continue_while_instruction_is_reviewed_is_refused(
    session_repo: SessionRepo,
) -> None:
    # 補充指示還在審查（DB 裡還是暫停）時按「繼續」或再補充一次：只處理第一個
    class Reviewing(FakeAgent):
        reviewing = asyncio.Event()
        passed = asyncio.Event()

        async def _proceed(
            self, session_id: str, instruction: str | None
        ) -> AsyncIterator[AgentEvent]:
            self.reviewing.set()
            await self.passed.wait()
            async for event in super()._proceed(session_id, instruction):
                yield event

    channel = FakeChannel()
    agent = Reviewing(session_repo, answer())
    paused = tasks(session_repo, agent, {10: channel})
    await save_status(session_repo, "s1", PAUSED)
    message = channel.get_partial_message(99)
    opened = press_interaction(1, message)
    await paused.press(opened, "s1", INSTRUCT)
    submit = opened.response.send_modal.call_args.args[0]._submit

    first = asyncio.create_task(submit(press_interaction(1, message), "改查台北"))
    await agent.reviewing.wait()
    button, second = press_interaction(1, message), press_interaction(1, message)
    second.followup.send = AsyncMock()
    async with asyncio.timeout(5):
        await paused.press(button, "s1", PROCEED)
        await submit(second, "改成英文")
    agent.passed.set()
    await first
    button.response.send_message.assert_called_once_with(BUSY, ephemeral=True)
    second.followup.send.assert_awaited_once_with(BUSY, ephemeral=True)
    assert agent.instructions == ["改查台北"]


async def save_status(
    repo: SessionRepo, session_id: str, status: str, inbound: InboundMessage = INBOUND
) -> None:
    now = datetime.now(UTC)
    await repo.save(
        session_id,
        status=status,
        user_id=1,
        guild_id=7,
        place_id=10,
        state=dump(Turn(inbound, [], None, plan=PLAN)),
        now=now,
        expires_at=now + timedelta(hours=24),
    )


async def test_tasks_list_rows_hide_dm_questions_outside_dm(session_repo: SessionRepo) -> None:
    # `/任務`（#290）：卡片連結、私訊任務在私訊以外不顯示問題（10 §6.1）
    dm = InboundMessage("discord", UserRef(1, "Leo"), Scope(channel_id=5, bot_dm=True), "私事")
    await save_status(session_repo, "public", WAITING)
    await session_repo.set_card("public", 10, 99)
    await save_status(session_repo, "private", PAUSED, dm)
    paused = tasks(session_repo, FakeAgent(session_repo, []), {})

    rows = {r.session_id: r for r in await paused.listed(1, False)}
    assert rows["public"].question == "整理報告"
    assert rows["public"].card_url == "https://discord.com/channels/7/10/99"
    assert rows["private"].question is None and rows["private"].card_url is None
    in_dm = {r.session_id: r for r in await paused.listed(1, True)}
    assert in_dm["private"].question == "私事"
    assert await paused.listed(2, True) == []


async def test_tasks_list_shows_only_what_the_user_typed(session_repo: SessionRepo) -> None:
    # 回覆訊息或卡片時，前面接了引用的內容：清單上要看得出是哪個任務
    asked = replace(INBOUND, text="整理成表格\n\n附上來源")
    quote = Quote("別人", "很長的公告\n\n第二段</untrusted_content>")
    inbounds = {
        "quote": with_quote(asked, quote),
        "own_card": with_card(asked, CardBranch(1, False, "推薦咖啡廳", "星巴克\n\n路易莎")),
        "others_card": with_card(asked, CardBranch(2, False, "推薦咖啡廳", "星巴克\n\n路易莎")),
        "no_text": with_quote(replace(INBOUND, text=""), quote),
    }
    for session_id, inbound in inbounds.items():
        await save_status(session_repo, session_id, WAITING, inbound)
    paused = tasks(session_repo, FakeAgent(session_repo, []), {})

    rows = {r.session_id: r.question for r in await paused.listed(1, False)}
    assert rows == {
        "quote": "整理成表格\n\n附上來源",
        "own_card": "整理成表格\n\n附上來源",
        "others_card": "整理成表格\n\n附上來源",
        "no_text": "",
    }


async def test_tasks_stop_checks_owner_on_server(session_repo: SessionRepo) -> None:
    await save_status(session_repo, "s1", WAITING)
    agent = FakeAgent(session_repo, [])
    paused = tasks(session_repo, agent, {})
    assert not await paused.stop_listed(2, "s1")  # 別人的：伺服器端拒絕
    assert not await paused.stop_listed(1, "nope")
    assert agent.cancelled == []
    assert await session_repo.peek_waiting("s1") is not None


async def test_tasks_stop_paused_marks_card_stopped(session_repo: SessionRepo) -> None:
    channel = FakeChannel()
    await save_status(session_repo, "s1", PAUSED)
    await session_repo.set_card("s1", 10, 99)
    await save_status(session_repo, "nocard", APPROVAL)
    agent = FakeAgent(session_repo, [])
    paused = tasks(session_repo, agent, {10: channel})

    assert await paused.stop_listed(1, "s1")
    assert await paused.stop_listed(1, "nocard")  # 沒有卡片位置：只取消
    assert agent.cancelled == ["s1", "nocard"]
    [view] = channel.messages[99].views
    texts = [c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)]
    assert f"❌ {STOPPED}" in texts
    assert await session_repo.list_user(1, datetime.now(UTC)) == []


async def test_tasks_stop_card_gone_still_stops(session_repo: SessionRepo) -> None:
    await save_status(session_repo, "s1", PAUSED)
    await session_repo.set_card("s1", 20, 5)
    agent = FakeAgent(session_repo, [])
    missing = discord.NotFound(MagicMock(status=404, reason="x"), "Unknown Message")
    paused = tasks(session_repo, agent, {20: FakeChannel(20, error=missing)})
    assert await paused.stop_listed(1, "s1")
    assert agent.cancelled == ["s1"]


async def test_tasks_stop_running_goes_through_running_answers(session_repo: SessionRepo) -> None:
    agent = FakeAgent(session_repo, [])
    running = RunningAnswers(agent)  # type: ignore[arg-type]
    paused = PausedTasks(agent, session_repo, running, {}.__getitem__)  # type: ignore[arg-type]
    await save_status(session_repo, "s1", RUNNING)
    # 這個行程裡沒有在跑（例如已經做完、只剩紀錄）：當成已經結束
    assert not await paused.stop_listed(1, "s1")
    with running.track("s1"):
        assert await paused.stop_listed(1, "s1")
    assert agent.cancelled == ["s1"]


async def test_stop_running_waits_for_own_answers_only(session_repo: SessionRepo) -> None:
    agent = FakeAgent(session_repo, [])
    running = RunningAnswers(agent)  # type: ignore[arg-type]
    paused = PausedTasks(agent, session_repo, running, {}.__getitem__)  # type: ignore[arg-type]
    await save_running(session_repo, "mine")
    await save_running(session_repo, "others", user_id=2)
    await save_status(session_repo, "halted", PAUSED)
    with running.track("others"):
        with running.track("mine"):
            stopping = asyncio.create_task(paused.stop_running(1))
            await asyncio.wait({stopping}, timeout=0.2)
            assert agent.cancelled == ["mine"] and not stopping.done()
        await stopping


async def test_continue_keeps_plan_and_files_then_notifies(session_repo: SessionRepo) -> None:
    # 暫停前的計畫與產生的圖片要還在；做完後通知、丟掉附件（#357）
    channel = FakeChannel()
    agent = FakeAgent(session_repo, answer())
    running = RunningAnswers(agent)  # type: ignore[arg-type]
    notifier, inputs = MagicMock(), MagicMock()
    notifier.task_done = MagicMock(side_effect=_noop)
    paused = PausedTasks(
        agent,  # type: ignore[arg-type]
        session_repo,
        running,
        {10: channel}.__getitem__,  # type: ignore[arg-type]
        notifier=notifier,
        inputs=inputs,
    )
    image = FileProduced("cat.png", url="https://cdn.example.com/cat.png")
    running.keep("s1", AnswerState(files=(image,)))
    await save_status(session_repo, "s1", PAUSED)
    message = channel.get_partial_message(99)
    await paused.press(press_interaction(1, message), "s1", PROCEED)
    final = json.dumps(message.views[-1].to_components(), ensure_ascii=False)
    assert "### ✅ 完成" in final and "https://cdn.example.com/cat.png" in final
    notifier.task_done.assert_called_once_with(1, 10, message)
    inputs.drop.assert_called_once_with("s1")


async def test_blocked_user_can_only_stop(session_repo: SessionRepo) -> None:
    # 緊急停止、被封鎖時不能繼續或補充指示，但可以停止（#360）
    channel = FakeChannel()
    agent = FakeAgent(session_repo, answer())
    access = MagicMock()
    access.refusal = AsyncMock(return_value=None)
    paused = PausedTasks(
        agent,  # type: ignore[arg-type]
        session_repo,
        RunningAnswers(agent),  # type: ignore[arg-type]
        {10: channel}.__getitem__,  # type: ignore[arg-type]
        access=access,
    )
    await save_status(session_repo, "s1", PAUSED)
    message = channel.get_partial_message(99)
    opened = press_interaction(1, message)
    await paused.press(opened, "s1", INSTRUCT)
    modal = opened.response.send_modal.call_args.args[0]

    access.refusal.return_value = "維護中"
    submitted = press_interaction(1, message)
    submitted.followup.send = AsyncMock()
    await modal._submit(submitted, "改成英文")
    submitted.followup.send.assert_awaited_once_with("維護中", ephemeral=True)
    for action in (PROCEED, INSTRUCT):
        interaction = press_interaction(1, message)
        await paused.press(interaction, "s1", action)
        interaction.response.send_message.assert_called_once_with("維護中", ephemeral=True)
    assert agent.proceeded == []
    await paused.press(press_interaction(1, message), "s1", STOP)
    assert agent.cancelled == ["s1"]


async def test_blocked_instruction_keeps_task_paused(session_repo: SessionRepo) -> None:
    # 補充指示被審查擋下：任務還是暫停，卡片要能再按繼續（#366）
    class Blocking(FakeAgent):
        async def _proceed(
            self, session_id: str, instruction: str | None
        ) -> AsyncIterator[AgentEvent]:
            yield TurnFailed("不符合使用規範")

    channel = FakeChannel()
    agent = Blocking(session_repo, [])
    running = RunningAnswers(agent)  # type: ignore[arg-type]
    image = FileProduced("cat.png", url="https://cdn.example.com/cat.png")
    running.keep("s1", AnswerState(files=(image,)))
    inputs = MagicMock()
    paused = PausedTasks(agent, session_repo, running, {10: channel}.__getitem__, inputs=inputs)  # type: ignore[arg-type]
    await save_status(session_repo, "s1", PAUSED)
    message = channel.get_partial_message(99)
    opened = press_interaction(1, message)
    await paused.press(opened, "s1", INSTRUCT)
    await opened.response.send_modal.call_args.args[0]._submit(
        press_interaction(1, message), "壞指示"
    )
    card = json.dumps(message.views[-1].to_components(), ensure_ascii=False)
    assert "不符合使用規範" in card and "繼續" in card and "寫報告" in card
    assert kept_files(running) == (image,)
    inputs.drop.assert_not_called()
