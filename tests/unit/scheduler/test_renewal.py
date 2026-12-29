"""重複的排程每 30 天續期（#586）：到期前 3 天問一次，沒續就暫停、可以恢復。"""

from datetime import datetime, timedelta

import pytest
from test_runner import AT, DAILY, START, Sessions, World

from shield_ai.scheduler import RENEW_EVERY, RUN, Delivery, zone
from shield_ai.scheduler.runner import ASK_BEFORE, ERROR, EXPIRED, REFUSED

DUE = START + RENEW_EVERY
ASK_AT = DUE - ASK_BEFORE


@pytest.fixture
def world(db_sessions: Sessions) -> World:
    return World(db_sessions)


async def add(world: World, user_id: int = 1) -> int:
    """重複的排程；下一次放在很久以後，只看續期。"""
    at = DAILY.next_after(START + timedelta(days=300), zone("Asia/Taipei"))
    assert at is not None
    return await world.repo.add(
        user_id, RUN, "整理新聞", DAILY.model_dump(mode="json"), "Asia/Taipei", at, START, DUE
    )


async def state(world: World) -> tuple[str, str | None]:
    [row] = await world.rows()
    return row.status, row.pause_reason


async def test_asks_once_three_days_before(world: World) -> None:
    task_id = await add(world)
    await world.tick(ASK_AT - timedelta(seconds=1), RUN)
    assert world.asked == []
    await world.tick(ASK_AT, RUN)
    await world.tick(ASK_AT + timedelta(days=1), RUN)
    assert world.asked == [(1, task_id, "整理新聞", DUE)]


async def test_not_renewed_is_paused_and_can_be_resumed(world: World) -> None:
    task_id = await add(world)
    await world.tick(ASK_AT, RUN)
    await world.tick(DUE - timedelta(seconds=1), RUN)
    assert await state(world) == ("active", None)
    await world.tick(DUE, RUN)
    assert await state(world) == ("paused", EXPIRED)
    # 過幾天才按：恢復，下一次從現在算，不補做
    world.now = DUE + timedelta(days=5)
    assert await world.scheduler.renew(1, task_id) == (world.now + RENEW_EVERY, False)
    [row] = await world.rows()
    assert (row.status, row.renew_asked_at) == ("active", None)
    assert row.next_run_at is not None and row.next_run_at > world.now
    assert row.next_run_at - world.now < timedelta(days=1, seconds=1)


async def test_renewed_in_time_is_asked_again_next_period(world: World) -> None:
    task_id = await add(world)
    await world.tick(ASK_AT, RUN)
    assert await world.scheduler.renew(1, task_id) == (ASK_AT + RENEW_EVERY, False)
    await world.tick(DUE, RUN)
    assert await state(world) == ("active", None) and len(world.asked) == 1
    await world.tick(ASK_AT + RENEW_EVERY - ASK_BEFORE, RUN)
    assert len(world.asked) == 2


async def test_late_ask_still_gives_three_days(world: World) -> None:
    """停機或暫時不能使用：沒問過的不會直接暫停，問了之後給滿 3 天。"""
    await add(world)
    world.blocked = {1}
    late: datetime = DUE + timedelta(days=10)
    await world.tick(late, RUN)
    assert world.asked == [] and await state(world) == ("active", None)
    world.blocked = set()
    await world.tick(late, RUN)
    assert world.asked[0][3] == late + ASK_BEFORE
    await world.tick(late + timedelta(days=1), RUN)
    assert await state(world) == ("active", None)
    await world.tick(late + ASK_BEFORE, RUN)
    assert await state(world) == ("paused", EXPIRED)


async def test_failed_ask_is_retried_and_refused_pauses(world: World) -> None:
    await add(world)
    world.results = [Delivery.FAILED, Delivery.REFUSED]
    await world.tick(ASK_AT, RUN)
    assert await state(world) == ("active", None)
    await world.tick(ASK_AT + timedelta(seconds=20), RUN)
    assert await state(world) == ("paused", REFUSED)


async def test_only_owner_can_renew(world: World) -> None:
    task_id = await add(world)
    assert await world.scheduler.renew(2, task_id) is None
    assert await world.scheduler.renew(1, task_id + 1) is None
    [row] = await world.rows()
    assert row.renew_by == DUE


async def test_renew_does_not_resume_other_pauses(world: World) -> None:
    task_id = await add(world)
    await world.repo.pause(task_id, ERROR)
    assert await world.scheduler.renew(1, task_id) == (world.now + RENEW_EVERY, True)
    assert await state(world) == ("paused", ERROR)


async def test_reminders_never_need_renewal(world: World) -> None:
    task_id = await world.add(DAILY)
    await world.tick(AT + timedelta(days=60), RUN)
    assert world.asked == [] and await world.scheduler.renew(1, task_id) is None
