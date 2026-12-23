import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.agent.events import PlanItem
from shield_ai.agent.inbound import Scope
from shield_ai.memory.episodes import (
    MAX_FILES,
    EpisodeStore,
    EpisodeWriter,
    Finished,
    format_task,
    parse,
)
from shield_ai.memory.store import ANYWHERE, DM_ONLY
from shield_ai.providers.base import Message
from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action, Category
from shield_ai.safety.moderation.moderator import Verdict
from shield_ai.storage.models import Episode

GUILD = Scope(channel_id=5, guild_id=9)
DM = Scope(channel_id=6, bot_dm=True)
PLAN = (PlanItem("找資料", "done"), PlanItem("寫報告", "done"))
REPLY = json.dumps({"title": "AI 政策研究", "summary": "整理各國 AI 政策，產出報告.md。"})


def task(*, plan: tuple[PlanItem, ...] = PLAN, files: tuple[str, ...] = (), scope: Scope = GUILD):
    return Finished(1, "s1", scope, "幫我研究 AI 政策", "報告在這裡", plan, files)


class FakeModel:
    def __init__(self, reply: str = REPLY) -> None:
        self.reply = reply
        self.calls: list[Sequence[Message]] = []

    async def __call__(self, user_id: int, session_id: str, messages: Sequence[Message]) -> str:
        self.calls.append(messages)
        return self.reply


class FakeModerator:
    def __init__(self, action: Action | None = Action.ALLOW) -> None:
        self.action = action
        self.fail_open: list[bool] = []

    async def check(
        self, text: str, *, response: str | None = None, allow_fail_open: bool = True
    ) -> Verdict:
        self.fail_open.append(allow_fail_open)
        if self.action is None:
            raise ModerationUnavailable("down")
        return Verdict(self.action, frozenset({Category.HATE}), "stub")


async def rows(sessions: async_sessionmaker[AsyncSession]) -> list[Episode]:
    async with sessions() as session:
        return list(await session.scalars(select(Episode).order_by(Episode.id)))


def writer(
    sessions: async_sessionmaker[AsyncSession],
    model: FakeModel | None = None,
    moderator: FakeModerator | None = None,
) -> EpisodeWriter:
    return EpisodeWriter(EpisodeStore(sessions), model or FakeModel(), moderator)  # type: ignore[arg-type]


def test_parse_accepts_fences_and_rejects_garbage() -> None:
    assert parse(f"好的\n```json\n{REPLY}\n```").title == "AI 政策研究"
    for bad in ("沒有 JSON", '{"title": "", "summary": "x"}', "{壞掉的"):
        with pytest.raises(ValueError):
            parse(bad)


def test_format_task_lists_plan_and_files() -> None:
    text = format_task("問題", PLAN, "回答", ["a.md", "b.csv"])
    assert "- 找資料" in text and "<files>a.md、b.csv</files>" in text
    assert "<plan>" not in format_task("問題", (), "回答", [])


async def test_writes_task_with_plan_or_files(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    moderator = FakeModerator()
    w = writer(migrated_sessions, moderator=moderator)
    assert await w.write(task(files=("報告.md",))) is not None
    assert await w.write(task(plan=(), files=("圖.png",), scope=DM)) is not None
    first, second = await rows(migrated_sessions)
    assert first.title == "AI 政策研究" and first.artifacts_json == ["報告.md"]
    assert first.session_id == "s1" and first.visibility == ANYWHERE
    # 和 bot 私訊裡做的任務公開頻道查不到（10 §6.1）
    assert second.visibility == DM_ONLY
    # 存下來會一直被讀出來：不吃 fail-open
    assert moderator.fail_open == [False, False]


async def test_simple_answer_is_not_written(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    model = FakeModel()
    w = writer(migrated_sessions, model)
    w.schedule(task(plan=(), files=()))
    assert model.calls == [] and await rows(migrated_sessions) == []


@pytest.mark.parametrize("action", [Action.BLOCK, None])
async def test_blocked_or_unavailable_moderation_writes_nothing(
    migrated_sessions: async_sessionmaker[AsyncSession], action: Action | None
) -> None:
    w = writer(migrated_sessions, moderator=FakeModerator(action))
    assert await w.write(task()) is None
    assert await rows(migrated_sessions) == []


async def test_bad_model_reply_writes_nothing(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    w = writer(migrated_sessions, FakeModel("抱歉，我做不到"))
    assert await w.write(task()) is None
    assert await rows(migrated_sessions) == []


async def test_keeps_files_within_limit(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    files = tuple(f"f{i}.txt" for i in range(MAX_FILES + 3))
    await writer(migrated_sessions).write(task(files=files))
    [episode] = await rows(migrated_sessions)
    assert episode.artifacts_json == list(files[:MAX_FILES])


async def test_store_drops_oldest_over_limit(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    start = datetime(2026, 12, 19, tzinfo=UTC)
    ticks = iter(start + timedelta(minutes=i) for i in range(10))
    store = EpisodeStore(migrated_sessions, max_episodes=3, clock=lambda: next(ticks))
    for i in range(4):
        await store.add(1, f"s{i}", title=f"t{i}", summary="x", artifacts=[], visibility=ANYWHERE)
    await store.add(2, "o", title="別人的", summary="x", artifacts=[], visibility=ANYWHERE)
    left = [(e.user_id, e.title) for e in await rows(migrated_sessions)]
    assert left == [(1, "t1"), (1, "t2"), (1, "t3"), (2, "別人的")]


async def test_search_ranks_by_matching_terms(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    store = EpisodeStore(migrated_sessions)
    for i, title in enumerate(["旅遊預算報告", "讀書報告", "實驗報告", "活動報告"]):
        await store.add(1, f"s{i}", title=title, summary="x", artifacts=[], visibility=ANYWHERE)
    found = await store.search(1, ["旅遊", "預算", "報告"], visibilities=(ANYWHERE,), limit=3)
    assert [e.title for e in found] == ["旅遊預算報告", "活動報告", "實驗報告"]


async def test_search_page_and_delete_respect_owner_and_visibility(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    store = EpisodeStore(migrated_sessions)
    public = await store.add(
        1, "a", title="AI 政策研究", summary="產出報告", artifacts=[], visibility=ANYWHERE
    )
    private = await store.add(
        1, "b", title="看診紀錄", summary="整理報告", artifacts=[], visibility=DM_ONLY
    )
    await store.add(2, "c", title="別人的報告", summary="x", artifacts=[], visibility=ANYWHERE)
    both = (ANYWHERE, DM_ONLY)

    async def found(query: list[str], visible: tuple[str, ...]) -> list[int]:
        return [e.id for e in await store.search(1, query, visibilities=visible, limit=5)]

    assert await found(["報告"], both) == [private, public]  # 兩個字走 LIKE，新的在前
    assert await found(["政策研究"], both) == [public]  # 三個字以上走 FTS5
    assert await found(["報告"], (ANYWHERE,)) == [public]
    assert await found([], both) == []
    page, total = await store.page(1, visibilities=(ANYWHERE,), offset=0, limit=5)
    assert [e.id for e in page] == [public] and total == 1
    # 公開頻道刪不到 dm_only 的；別人的也刪不到
    assert not await store.delete(1, private, visibilities=(ANYWHERE,))
    assert not await store.delete(2, public, visibilities=both)
    assert await store.delete(1, public, visibilities=(ANYWHERE,))
    assert [e.title for e in await rows(migrated_sessions)] == ["看診紀錄", "別人的報告"]
