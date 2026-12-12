"""審查 fail-open 的狀態（02 §4.3、#132）：到期、稽核、讀不到時 fail-closed。"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from shield_ai.control.fail_open import FAIL_OPEN, MAX_HOURS, FailOpen, ModerationFailOpen
from shield_ai.safety.moderation.base import CategoryScore, ModerationUnavailable
from shield_ai.safety.moderation.categories import Action, Category
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import AuditRepo
from shield_ai.storage.models import RuntimeSetting

NOW = datetime(2026, 12, 12, 4, tzinfo=UTC)  # 台灣時間 12:00
OWNER = 1


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def fail_open(db_sessions: async_sessionmaker[AsyncSession], clock: Clock) -> ModerationFailOpen:
    return ModerationFailOpen(AccessRepo(db_sessions), clock=clock)


async def _audit(db: async_sessionmaker[AsyncSession]) -> list[Any]:
    rows = await AuditRepo(db).recent(10)
    return [(r.actor_id, r.action, r.target, r.old, r.new, r.reason) for r in reversed(rows)]


async def test_default_is_fail_closed(fail_open: ModerationFailOpen) -> None:
    assert await fail_open.status() is None and not await fail_open.active()


async def test_enable_writes_state_and_audit_together(
    fail_open: ModerationFailOpen, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    found = await fail_open.enable(3, actor_id=OWNER, reason=" NIM 當機 ")
    assert found == FailOpen(NOW + timedelta(hours=3), "NIM 當機")
    assert await fail_open.status() == found and await fail_open.active()
    value = {"until": (NOW + timedelta(hours=3)).isoformat(), "reason": "NIM 當機"}
    assert await _audit(db_sessions) == [
        (OWNER, "moderation.fail_open", "runtime:moderation_fail_open", None, value, "NIM 當機")
    ]


async def test_expires_on_read(fail_open: ModerationFailOpen, clock: Clock) -> None:
    await fail_open.enable(1, actor_id=OWNER, reason="x")
    clock.now = NOW + timedelta(minutes=59)
    assert await fail_open.active()
    clock.now = NOW + timedelta(hours=1)  # 剛好到期就恢復
    assert await fail_open.status() is None and not await fail_open.active()
    # 已經到期的不能「提前恢復」，也不寫稽核
    assert not await fail_open.disable(actor_id=OWNER)


async def test_disable_early_is_audited(
    fail_open: ModerationFailOpen, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await fail_open.enable(2, actor_id=OWNER, reason="x")
    assert await fail_open.disable(actor_id=2)
    assert not await fail_open.active()
    rows = await _audit(db_sessions)
    assert [r[:3] for r in rows] == [
        (OWNER, "moderation.fail_open", "runtime:moderation_fail_open"),
        (2, "moderation.fail_closed", "runtime:moderation_fail_open"),
    ]
    assert rows[1][3]["reason"] == "x" and rows[1][4] is None
    # 再按一次：本來就是 fail-closed，不寫
    assert not await fail_open.disable(actor_id=2)
    assert len(await _audit(db_sessions)) == 2


async def test_concurrent_disable_writes_one_audit(
    fail_open: ModerationFailOpen,
    db_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#218：第一個讀完狀態後停一下，第二個要等它寫完，看到的是已經恢復。"""
    await fail_open.enable(2, actor_id=OWNER, reason="x")
    read, delays = AsyncSession.get, iter([0.2])

    async def get(self: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        row = await read(self, *args, **kwargs)
        await asyncio.sleep(next(delays, 0))
        return row

    monkeypatch.setattr(AsyncSession, "get", get)
    results = await asyncio.gather(fail_open.disable(actor_id=1), fail_open.disable(actor_id=2))
    assert sorted(results) == [False, True]
    assert [r[1] for r in await _audit(db_sessions)] == [
        "moderation.fail_open",
        "moderation.fail_closed",
    ]


async def test_enable_again_replaces_the_previous_one(
    fail_open: ModerationFailOpen, db_sessions: async_sessionmaker[AsyncSession]
) -> None:
    await fail_open.enable(1, actor_id=OWNER, reason="第一次")
    found = await fail_open.enable(5, actor_id=OWNER, reason="第二次")
    assert await fail_open.status() == found
    rows = await _audit(db_sessions)
    assert rows[1][3]["reason"] == "第一次" and rows[1][4]["reason"] == "第二次"


@pytest.mark.parametrize("hours", [0, -1, MAX_HOURS + 1, 100])
async def test_enable_rejects_bad_hours(
    fail_open: ModerationFailOpen, db_sessions: async_sessionmaker[AsyncSession], hours: int
) -> None:
    with pytest.raises(ValueError):
        await fail_open.enable(hours, actor_id=OWNER, reason="x")
    assert not await fail_open.active() and await _audit(db_sessions) == []


async def test_enable_accepts_the_limits(fail_open: ModerationFailOpen) -> None:
    assert (await fail_open.enable(1, actor_id=OWNER, reason="x")).until == NOW + timedelta(hours=1)
    found = await fail_open.enable(MAX_HOURS, actor_id=OWNER, reason="x")
    assert found.until == NOW + timedelta(hours=24)


@pytest.mark.parametrize("reason", ["", "   \n"])
async def test_enable_requires_a_reason(
    fail_open: ModerationFailOpen, db_sessions: async_sessionmaker[AsyncSession], reason: str
) -> None:
    with pytest.raises(ValueError):
        await fail_open.enable(1, actor_id=OWNER, reason=reason)
    assert await _audit(db_sessions) == []


@pytest.mark.parametrize(
    "value",
    [
        True,
        "yes",
        {},
        {"until": "壞掉", "reason": "x"},
        {"until": NOW.replace(tzinfo=None).isoformat() + "x", "reason": "x"},
        # 沒有時區的時間不知道是哪一區，不採用
        {"until": (NOW + timedelta(hours=5)).replace(tzinfo=None).isoformat(), "reason": "x"},
        {"until": (NOW + timedelta(hours=5)).isoformat()},
        {"until": 12345, "reason": "x"},
    ],
)
async def test_unreadable_value_is_fail_closed(
    fail_open: ModerationFailOpen, db_sessions: async_sessionmaker[AsyncSession], value: Any
) -> None:
    async with db_sessions.begin() as session:
        session.add(RuntimeSetting(key=FAIL_OPEN, value=value, updated_by=OWNER, updated_at=NOW))
    assert await fail_open.status() is None and not await fail_open.active()


async def test_database_error_is_fail_closed(
    db_sessions: async_sessionmaker[AsyncSession], clock: Clock
) -> None:
    class Broken(AccessRepo):
        async def runtime(self, keys: list[str]) -> dict[str, Any]:
            raise OSError("database is locked")

    repo = AccessRepo(db_sessions)
    await ModerationFailOpen(repo, clock=clock).enable(1, actor_id=OWNER, reason="x")
    broken = ModerationFailOpen(Broken(db_sessions), clock=clock)
    with capture_logs() as logs:
        assert not await broken.active()
    assert logs[-1]["event"] == "moderation_fail_open_unreadable"
    assert logs[-1]["error"] == "OSError"
    # 面板讀狀態時看得到錯誤，不會假裝是 fail-closed
    with pytest.raises(OSError):
        await broken.status()


class _Down:
    name = "down"

    async def classify(self, text: str, *, response: str | None = None) -> tuple[Any, ...]:
        raise ModerationUnavailable("壞了")


class _Blocks:
    name = "blocks"

    async def classify(self, text: str, *, response: str | None = None) -> tuple[Any, ...]:
        return (CategoryScore(Category.MINORS, 1.0),)


async def test_moderator_follows_the_stored_state(
    fail_open: ModerationFailOpen, clock: Clock
) -> None:
    down = Moderator([_Down()], fail_open=fail_open.active)
    with pytest.raises(ModerationUnavailable):
        await down.check("x")
    await fail_open.enable(1, actor_id=OWNER, reason="x")
    assert (await down.check("x")).action is Action.ALLOW
    # 審查正常判定擋下的照擋
    assert (
        await Moderator([_Blocks()], fail_open=fail_open.active).check("x")
    ).action is Action.BLOCK
    # 到期後恢復 fail-closed
    clock.now = NOW + timedelta(hours=1)
    with pytest.raises(ModerationUnavailable):
        await down.check("x")
    # 提前恢復
    clock.now = NOW
    await fail_open.enable(1, actor_id=OWNER, reason="x")
    await fail_open.disable(actor_id=OWNER)
    with pytest.raises(ModerationUnavailable):
        await down.check("x")
