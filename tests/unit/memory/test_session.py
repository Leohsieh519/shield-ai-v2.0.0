import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from shield_ai.agent.inbound import Scope
from shield_ai.memory.session import ConversationMemory, place_id
from shield_ai.providers.base import Message
from shield_ai.storage.conversations import ConversationRepo

CHANNEL = Scope(channel_id=10, guild_id=1)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 6, 12, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def make(repo: ConversationRepo, clock: Clock | None = None, **kwargs: Any) -> ConversationMemory:
    return ConversationMemory(repo, clock=clock or Clock(), **kwargs)


async def ask(memory: ConversationMemory, user: int, scope: Scope, q: str, a: str) -> None:
    loaded = await memory.load(user, scope)
    await memory.save_turn(loaded, q, a, reasoning=None)


async def test_first_time_until_any_conversation_is_saved(
    conversation_repo: ConversationRepo,
) -> None:
    memory = make(conversation_repo)
    assert await memory.first_time(1)
    await ask(memory, 1, CHANNEL, "q", "a")
    assert not await memory.first_time(1)
    # 換個地方、開新對話都不算第一次；別人還是第一次
    await memory.reset(1, CHANNEL)
    assert not await memory.first_time(1)
    assert await memory.first_time(2)


def test_place_id_prefers_thread() -> None:
    assert place_id(Scope(channel_id=10)) == 10
    assert place_id(Scope(channel_id=10, thread_id=20)) == 20


async def test_first_load_is_new_and_empty(conversation_repo: ConversationRepo) -> None:
    loaded = await make(conversation_repo).load(1, CHANNEL)
    assert loaded.is_new
    assert loaded.history == ()


async def test_continues_with_history_and_reasoning(conversation_repo: ConversationRepo) -> None:
    memory = make(conversation_repo)
    loaded = await memory.load(1, CHANNEL)
    await memory.save_turn(loaded, "台中天氣？", "晴天", reasoning="查了一下")
    again = await memory.load(1, CHANNEL)
    assert not again.is_new
    assert again.history == (
        Message("user", "台中天氣？"),
        Message("assistant", "晴天", reasoning="查了一下"),
    )


async def test_two_first_questions_share_one_conversation(
    conversation_repo: ConversationRepo,
) -> None:
    # 在沒有對話的地方連續問兩題，第二題開始時第一題還沒回答完：之後兩題都要接得上
    memory = make(conversation_repo)
    first, second = await memory.load(1, CHANNEL), await memory.load(1, CHANNEL)
    await memory.save_turn(first, "台中天氣？", "晴天", None)
    await memory.save_turn(second, "台北呢？", "下雨", None)
    history = (await memory.load(1, CHANNEL)).history
    assert [m.content for m in history] == ["台中天氣？", "晴天", "台北呢？", "下雨"]


async def test_users_and_places_are_isolated(conversation_repo: ConversationRepo) -> None:
    memory = make(conversation_repo)
    await ask(memory, 1, CHANNEL, "A 的問題", "A 的回答")
    assert (await memory.load(2, CHANNEL)).history == ()  # 同頻道的另一個人
    assert (await memory.load(1, Scope(channel_id=99))).history == ()  # 同一人在私訊
    assert (await memory.load(1, Scope(channel_id=10, thread_id=5))).history == ()  # 討論串


async def test_idle_starts_new_conversation(conversation_repo: ConversationRepo) -> None:
    clock = Clock()
    memory = make(conversation_repo, clock)
    await ask(memory, 1, CHANNEL, "q", "a")
    clock.now += timedelta(hours=11, minutes=59)
    assert not (await memory.load(1, CHANNEL)).is_new
    clock.now += timedelta(hours=12, minutes=1)
    loaded = await memory.load(1, CHANNEL)
    assert loaded.is_new
    assert loaded.history == ()


async def test_activity_extends_idle_window(conversation_repo: ConversationRepo) -> None:
    clock = Clock()
    memory = make(conversation_repo, clock)
    await ask(memory, 1, CHANNEL, "q1", "a1")
    clock.now += timedelta(hours=10)
    await ask(memory, 1, CHANNEL, "q2", "a2")
    clock.now += timedelta(hours=10)
    assert len((await memory.load(1, CHANNEL)).history) == 4


async def test_reset_starts_new_conversation(conversation_repo: ConversationRepo) -> None:
    memory = make(conversation_repo)
    await ask(memory, 1, CHANNEL, "q", "a")
    await memory.reset(1, CHANNEL)
    assert (await memory.load(1, CHANNEL)).is_new


async def test_keeps_only_recent_turns(conversation_repo: ConversationRepo) -> None:
    memory = make(conversation_repo, max_turns=3)
    for i in range(5):
        await ask(memory, 1, CHANNEL, f"q{i}", f"a{i}")
    history = (await memory.load(1, CHANNEL)).history
    assert [m.content for m in history] == ["q2", "a2", "q3", "a3", "q4", "a4"]


async def test_char_budget_drops_whole_old_turns(conversation_repo: ConversationRepo) -> None:
    memory = make(conversation_repo, max_chars=25)
    loaded = await memory.load(1, CHANNEL)
    await memory.save_turn(loaded, "q" * 10, "a" * 10, reasoning=None)
    loaded = await memory.load(1, CHANNEL)
    await memory.save_turn(loaded, "Q", "A", reasoning="r" * 20)  # 思考內容也算字數
    history = (await memory.load(1, CHANNEL)).history
    assert [m.content for m in history] == ["Q", "A"]


async def test_long_reasoning_does_not_drop_the_latest_turn(
    conversation_repo: ConversationRepo,
) -> None:
    memory = make(conversation_repo, max_chars=25)
    await memory.save_turn(await memory.load(1, CHANNEL), "old", "old", reasoning=None)
    await memory.save_turn(await memory.load(1, CHANNEL), "q" * 10, "a" * 10, reasoning="r" * 30)
    assert (await memory.load(1, CHANNEL)).history == (
        Message("user", "q" * 10),
        Message("assistant", "a" * 10),
    )
    # 連問答本身都超過上限時也保留
    await memory.save_turn(await memory.load(1, CHANNEL), "Q" * 20, "A" * 20, reasoning="r")
    assert [m.content for m in (await memory.load(1, CHANNEL)).history] == ["Q" * 20, "A" * 20]


async def test_last_answer_is_the_current_conversations_latest(
    conversation_repo: ConversationRepo,
) -> None:
    memory = make(conversation_repo)
    assert await memory.last_answer(1, CHANNEL) is None
    await ask(memory, 1, CHANNEL, "q1", "a1")
    await ask(memory, 1, CHANNEL, "q2", "a2")
    assert await memory.last_answer(1, CHANNEL) == "a2"
    await memory.reset(1, CHANNEL)
    assert await memory.last_answer(1, CHANNEL) is None


# ── 滾動摘要（#259）──


class FakeSummarizer:
    def __init__(self, reply: str = "摘要", *, fail: bool = False) -> None:
        self.reply = reply
        self.fail = fail
        self.inputs: list[str] = []

    async def __call__(self, user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        self.inputs.append(messages[-1].content)
        if self.fail:
            raise RuntimeError("boom")
        return self.reply


async def settle(memory: ConversationMemory) -> None:
    await asyncio.gather(*memory._tasks)


async def test_fallen_turns_are_summarized_and_loaded(conversation_repo: ConversationRepo) -> None:
    summarize = FakeSummarizer("使用者想去台中")
    memory = make(conversation_repo, max_turns=2, summarize=summarize)
    for i in range(2):
        await ask(memory, 1, CHANNEL, f"q{i}", f"a{i}")
        await settle(memory)
    assert summarize.inputs == []  # 還沒有掉出視窗的輪次

    await ask(memory, 1, CHANNEL, "q2", "a2")
    await settle(memory)
    assert summarize.inputs == ["使用者：q0\n\n助理：a0"]
    loaded = await memory.load(1, CHANNEL)
    assert loaded.summary == "使用者想去台中"
    assert [m.content for m in loaded.history] == ["q1", "a1", "q2", "a2"]

    # 下一輪只送新掉出的輪次，連同之前的摘要合併
    await ask(memory, 1, CHANNEL, "q3", "a3")
    await settle(memory)
    assert summarize.inputs[-1] == "之前的摘要：\n使用者想去台中\n\n使用者：q1\n\n助理：a1"


async def test_summary_failure_is_retried_next_turn(conversation_repo: ConversationRepo) -> None:
    summarize = FakeSummarizer(fail=True)
    memory = make(conversation_repo, max_turns=1, summarize=summarize)
    for i in range(2):
        await ask(memory, 1, CHANNEL, f"q{i}", f"a{i}")
        await settle(memory)
    assert (await memory.load(1, CHANNEL)).summary is None
    summarize.fail = False
    await ask(memory, 1, CHANNEL, "q2", "a2")
    await settle(memory)
    assert summarize.inputs[-1] == "使用者：q0\n\n助理：a0\n\n使用者：q1\n\n助理：a1"
    assert (await memory.load(1, CHANNEL)).summary == "摘要"


async def test_new_conversation_has_no_summary(conversation_repo: ConversationRepo) -> None:
    memory = make(conversation_repo, max_turns=1, summarize=FakeSummarizer())
    for i in range(2):
        await ask(memory, 1, CHANNEL, f"q{i}", f"a{i}")
        await settle(memory)
    await memory.reset(1, CHANNEL)
    assert (await memory.load(1, CHANNEL)).summary is None


async def test_long_backlog_is_summarized_in_batches(conversation_repo: ConversationRepo) -> None:
    """掉出視窗的舊訊息很多時，一次只送 `MAX_SUMMARY_BATCH` 則，其餘之後幾輪接著整理。"""
    memory = make(conversation_repo, max_turns=1)
    for i in range(13):
        await ask(memory, 1, CHANNEL, f"q{i}", f"a{i}")
    summarize = FakeSummarizer()
    memory = make(conversation_repo, max_turns=1, summarize=summarize)
    conversation_id = (await memory.load(1, CHANNEL)).conversation_id
    assert conversation_id is not None
    await memory.summarize(1, conversation_id)
    assert summarize.inputs[-1].count("使用者：") == 10
    await memory.summarize(1, conversation_id)
    assert summarize.inputs[-1].startswith("之前的摘要：") and "使用者：q10" in summarize.inputs[-1]
    assert "使用者：q12" not in summarize.inputs[-1]  # 最近一輪還在視窗裡
