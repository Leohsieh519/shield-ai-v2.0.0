"""除錯模式（02 §3.0、§6、#132 Leo 2026-12-12 決定）：時效、稽核、不給看的情況、不含原文。"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.debug_mode import MAX_HOURS, DebugMode
from shield_ai.memory.privacy import UserData
from shield_ai.storage.audit import AuditRepo
from shield_ai.storage.conversations import ConversationRepo, StoredAttachment
from shield_ai.storage.debug import KEY_PREFIX, PAGE_MESSAGES, DebugRepo, DebugSession
from shield_ai.storage.models import ConversationMessage, RuntimeSetting, UserProfile
from shield_ai.storage.moderation import ModerationRepo

NOW = datetime(2026, 12, 12, 4, tzinfo=UTC)
OWNER, TARGET, OTHER = 1, 500, 600
SECRET = "機密原文-3f9a"


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def debug(db_sessions: async_sessionmaker[AsyncSession], clock: Clock) -> DebugMode:
    return DebugMode(DebugRepo(db_sessions, retention_days=30), clock=clock)


async def _audit(db: async_sessionmaker[AsyncSession]) -> list[Any]:
    rows = await AuditRepo(db).recent(50)
    return [(r.actor_id, r.action, r.target, r.old, r.new, r.reason) for r in reversed(rows)]


async def _talk(
    repo: ConversationRepo, user_id: int, turns: int, *, place: int = 1, at: datetime = NOW
) -> int:
    conversation = None
    for i in range(turns):
        conversation = await repo.add_turn(
            conversation,
            user_id=user_id,
            place_id=place,
            guild_id=None,
            question=f"{SECRET} 問{i}",
            answer=f"{SECRET} 答{i}",
            reasoning="思考內容不顯示",
            now=at + timedelta(minutes=i),
            attachments=[StoredAttachment(i + 1, "a.txt", "text", 1, "附件內容不顯示")],
        )
    assert conversation is not None
    return conversation


async def test_default_is_off_and_view_refuses(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    assert await debug.active() == []
    assert await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER) is None
    assert await _audit(db_sessions) == []  # 沒開就不讀、不寫稽核


async def test_enable_writes_state_and_audit_together(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    found = await debug.enable(TARGET, 3, actor_id=OWNER, reason=" 使用者回報壞掉 ")
    until = NOW + timedelta(hours=3)
    assert found == DebugSession(TARGET, until, "使用者回報壞掉")
    assert await debug.active() == [found]
    value = {"until": until.isoformat(), "reason": "使用者回報壞掉"}
    assert await _audit(db_sessions) == [
        (OWNER, "debug.on", f"user:{TARGET}", None, value, "使用者回報壞掉")
    ]


@pytest.mark.parametrize(
    ("hours", "reason"), [(0, "x"), (MAX_HOURS + 1, "x"), (-1, "x"), (1, ""), (1, "  \n ")]
)
async def test_enable_validates_hours_and_requires_reason(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession], hours: int, reason: str
) -> None:
    with pytest.raises(ValueError):
        await debug.enable(TARGET, hours, actor_id=OWNER, reason=reason)
    assert await debug.active() == [] and await _audit(db_sessions) == []


async def test_max_hours_is_accepted(debug: DebugMode) -> None:
    found = await debug.enable(TARGET, MAX_HOURS, actor_id=OWNER, reason="x")
    assert found.until == NOW + timedelta(hours=24)


async def test_enable_again_replaces_and_keeps_old_value_in_audit(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await debug.enable(TARGET, 1, actor_id=OWNER, reason="一")
    await debug.enable(TARGET, 2, actor_id=OWNER, reason="二")
    assert [(s.until, s.reason) for s in await debug.active()] == [(NOW + timedelta(hours=2), "二")]
    rows = await _audit(db_sessions)
    assert rows[1][3] == rows[0][4] and rows[1][4]["reason"] == "二"


async def test_active_lists_every_user_soonest_first(debug: DebugMode) -> None:
    await debug.enable(OTHER, 5, actor_id=OWNER, reason="b")
    await debug.enable(TARGET, 2, actor_id=OWNER, reason="a")
    assert [s.user_id for s in await debug.active()] == [TARGET, OTHER]


async def test_expires_on_read_exactly_at_until(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    conversations = ConversationRepo(db_sessions)
    await _talk(conversations, TARGET, 1)
    await debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    clock.now = NOW + timedelta(minutes=59, seconds=59)
    assert await debug.active() and await debug.view(
        TARGET, conversation_id=None, page=0, actor_id=OWNER
    )
    before = len(await _audit(db_sessions))
    clock.now = NOW + timedelta(hours=1)  # 剛好到期就是到期
    assert await debug.active() == []
    assert await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER) is None
    assert not await debug.disable(TARGET, actor_id=OWNER)  # 已到期的不能「提前關閉」
    assert len(await _audit(db_sessions)) == before  # 到期不寫稽核，拒絕的查看也不寫


@pytest.mark.parametrize(
    "value",
    [
        None,
        "x",
        [],
        {},
        {"until": "2026-12-12T09:00:00+00:00"},  # 沒有原因
        {"reason": "x"},  # 沒有到期時間
        {"until": "2026-12-12T09:00:00", "reason": "x"},  # 沒有時區
        {"until": "不是時間", "reason": "x"},
        {"until": 123, "reason": "x"},
        {"until": None, "reason": "x"},
    ],
)
async def test_unreadable_values_count_as_off(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession], value: Any
) -> None:
    await _talk(ConversationRepo(db_sessions), TARGET, 1)
    async with db_sessions.begin() as session:
        session.add(
            RuntimeSetting(key=f"{KEY_PREFIX}{TARGET}", value=value, updated_by=1, updated_at=NOW)
        )
        session.add(
            RuntimeSetting(key=f"{KEY_PREFIX}abc", value=None, updated_by=1, updated_at=NOW)
        )
    assert await debug.active() == []
    assert await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER) is None
    assert not await debug.disable(TARGET, actor_id=OWNER)
    assert await _audit(db_sessions) == []


async def test_disable_early_is_audited_and_stops_viewing(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _talk(ConversationRepo(db_sessions), TARGET, 1)
    await debug.enable(TARGET, 2, actor_id=OWNER, reason="x")
    assert await debug.disable(TARGET, actor_id=2)
    assert await debug.active() == []
    assert await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER) is None
    rows = await _audit(db_sessions)
    assert [r[:3] for r in rows] == [
        (OWNER, "debug.on", f"user:{TARGET}"),
        (2, "debug.off", f"user:{TARGET}"),
    ]
    assert rows[1][3] is not None and rows[1][4] is None
    assert not await debug.disable(TARGET, actor_id=OWNER)  # 本來就沒開：不寫
    assert len(await _audit(db_sessions)) == 2


def _pause_after_first_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """下一個操作讀完狀態後停一下：沒有先取得寫入鎖的話，同時進行的操作一定會插進來。"""
    read, delays = AsyncSession.get, iter([0.2])

    async def get(self: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        row = await read(self, *args, **kwargs)
        await asyncio.sleep(next(delays, 0))
        return row

    monkeypatch.setattr(AsyncSession, "get", get)


async def test_concurrent_disable_writes_one_audit(
    debug: DebugMode,
    db_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await debug.enable(TARGET, 2, actor_id=OWNER, reason="x")
    _pause_after_first_read(monkeypatch)
    results = await asyncio.gather(
        debug.disable(TARGET, actor_id=OWNER), debug.disable(TARGET, actor_id=3)
    )
    assert sorted(results) == [False, True]
    assert [r[1] for r in await _audit(db_sessions)] == ["debug.on", "debug.off"]


async def test_view_is_never_audited_after_a_concurrent_disable(
    debug: DebugMode,
    db_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """確認還開著之後，關閉要等這次查看寫完稽核；不會出現「已關閉之後又看了」。"""
    await debug.enable(TARGET, 2, actor_id=OWNER, reason="x")
    _pause_after_first_read(monkeypatch)

    async def disable_midway() -> bool:
        await asyncio.sleep(0.05)
        return await debug.disable(TARGET, actor_id=OWNER)

    shown, closed = await asyncio.gather(
        debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER), disable_midway()
    )
    assert shown is not None and closed
    assert [r[1] for r in await _audit(db_sessions)] == ["debug.on", "debug.view", "debug.off"]


async def test_view_shows_only_user_and_assistant_messages_newest_page_first(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    conversations = ConversationRepo(db_sessions)
    conversation = await _talk(conversations, TARGET, 5)  # 10 則 → 2 頁
    async with db_sessions.begin() as session:  # 不顯示的角色：工具輸出
        session.add(
            ConversationMessage(
                conversation_id=conversation, role="tool", content="工具輸出不顯示", created_at=NOW
            )
        )
    await debug.enable(TARGET, 1, actor_id=OWNER, reason="x")

    first = await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER)
    assert first is not None and first.conversation_id == conversation
    assert (first.page, first.pages, first.until) == (0, 2, NOW + timedelta(hours=1))
    assert [m.content for m in first.messages] == [
        f"{SECRET} {kind}{i}" for i in (2, 3, 4) for kind in "問答"
    ]
    assert len(first.messages) == PAGE_MESSAGES
    older = await debug.view(TARGET, conversation_id=conversation, page=1, actor_id=OWNER)
    assert older is not None and [m.role for m in older.messages] == ["user", "assistant"] * 2
    everything = "".join(m.content for p in (first, older) for m in p.messages)
    assert "工具輸出" not in everything and "思考內容" not in everything
    assert "附件內容" not in everything
    # 頁數超出範圍時夾在有效範圍裡
    assert (
        await debug.view(TARGET, conversation_id=conversation, page=99, actor_id=OWNER)
    ).page == 1  # type: ignore[union-attr]
    assert (
        await debug.view(TARGET, conversation_id=conversation, page=-3, actor_id=OWNER)
    ).page == 0  # type: ignore[union-attr]


async def test_view_conversation_choices_and_ownership(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    conversations = ConversationRepo(db_sessions)
    oldest = await _talk(conversations, TARGET, 1, place=1, at=NOW - timedelta(days=3))
    newest = await _talk(conversations, TARGET, 1, place=2, at=NOW - timedelta(days=1))
    others = await _talk(conversations, OTHER, 1, place=3)
    await debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    page = await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER)
    assert page is not None and [c.id for c in page.conversations] == [newest, oldest]
    assert page.conversation_id == newest and page.conversations[0].messages == 2
    picked = await debug.view(TARGET, conversation_id=oldest, page=0, actor_id=OWNER)
    assert picked is not None and picked.conversation_id == oldest
    # 選單的值是使用者端送來的：別人的對話、不存在的對話都不能看，退回這位使用者最新的
    for foreign in (others, 99999):
        page = await debug.view(TARGET, conversation_id=foreign, page=0, actor_id=OWNER)
        assert page is not None and page.conversation_id == newest
        assert all(m.content.startswith(SECRET) for m in page.messages)


async def test_view_lists_at_most_ten_recent_conversations(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    conversations = ConversationRepo(db_sessions)
    for i in range(12):
        await _talk(conversations, TARGET, 1, place=i, at=NOW - timedelta(hours=12 - i))
    await debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    page = await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER)
    assert page is not None and len(page.conversations) == 10


async def test_view_with_nothing_retained_is_empty_but_audited(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    page = await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER)
    assert page is not None
    assert (page.conversations, page.conversation_id, page.messages) == ([], None, [])
    assert (await _audit(db_sessions))[-1][1:3] == ("debug.view", f"user:{TARGET}")


async def test_every_view_is_audited_without_content(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    conversation = await _talk(ConversationRepo(db_sessions), TARGET, 5)
    await debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER)
    await debug.view(TARGET, conversation_id=conversation, page=1, actor_id=9)
    views = [r for r in await _audit(db_sessions) if r[1] == "debug.view"]
    assert views == [
        (
            OWNER,
            "debug.view",
            f"user:{TARGET}",
            None,
            {"conversation": conversation, "page": 0},
            None,
        ),
        (9, "debug.view", f"user:{TARGET}", None, {"conversation": conversation, "page": 1}, None),
    ]
    assert SECRET not in repr(await _audit(db_sessions))


async def test_view_is_refused_when_audit_cannot_be_written(
    debug: DebugMode,
    db_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _talk(ConversationRepo(db_sessions), TARGET, 1)
    await debug.enable(TARGET, 1, actor_id=OWNER, reason="x")

    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr("shield_ai.storage.debug.add_audit", broken)
    with pytest.raises(RuntimeError):
        await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER)
    monkeypatch.undo()
    assert [r[1] for r in await _audit(db_sessions)] == ["debug.on"]  # 沒有留下半筆稽核


async def test_forgetting_a_user_removes_content_and_leaves_debug_state_harmless(
    debug: DebugMode, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    """「刪除我的所有資料」不碰 `runtime_settings`：`debug:<id>` 留著，但沒有內容可看。"""
    await _talk(ConversationRepo(db_sessions), TARGET, 2)
    await debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    await UserData(db_sessions, ModerationRepo(db_sessions, master_key=b"k" * 32)).delete(TARGET)
    page = await debug.view(TARGET, conversation_id=None, page=0, actor_id=OWNER)
    assert page is not None
    assert (page.conversations, page.conversation_id, page.messages) == ([], None, [])


@pytest.mark.parametrize(("own_days", "limit"), [(None, 30), (7, 7), (0, 0), (90, 30)])
async def test_view_hides_conversations_past_retention_before_cleanup_runs(
    debug: DebugMode,
    db_sessions: async_sessionmaker[AsyncSession],
    own_days: int | None,
    limit: int,
) -> None:
    """每日清理還沒跑：過了保留期限的也看不到，直接指定對話編號也一樣（#132 只顯示保留期限內）。"""
    if own_days is not None:
        async with db_sessions.begin() as session:
            session.add(UserProfile(user_id=TARGET, retention_days=own_days, updated_at=NOW))
    repo = ConversationRepo(db_sessions)
    edge = NOW - timedelta(days=limit)
    expired = await _talk(repo, TARGET, 1, place=1, at=edge - timedelta(seconds=1))
    kept = await _talk(repo, TARGET, 1, place=2, at=edge)
    await debug.enable(TARGET, 1, actor_id=OWNER, reason="x")
    for picked in (None, expired):
        shown = await debug.view(TARGET, conversation_id=picked, page=0, actor_id=OWNER)
        assert shown is not None
        assert [c.id for c in shown.conversations] == [kept] and shown.conversation_id == kept
