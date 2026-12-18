from datetime import UTC, datetime, timedelta

from shield_ai.storage.sessions import RUNNING, WAITING, PausedSession, SessionRepo

NOW = datetime(2026, 12, 7, tzinfo=UTC)


async def save(
    repo: SessionRepo, session_id: str, state: str = "{}", status: str = WAITING
) -> None:
    await repo.save(
        session_id,
        status=status,
        user_id=1,
        guild_id=None,
        place_id=2,
        state=state,
        now=NOW,
        expires_at=NOW + timedelta(hours=1),
    )


async def test_take_waiting_only_once(session_repo: SessionRepo) -> None:
    await save(session_repo, "s1", "狀態" * 300)  # 超過壓縮門檻
    waiting = await session_repo.take_waiting("s1")
    assert waiting is not None
    assert (waiting.user_id, waiting.state, waiting.expires_at) == (
        1,
        "狀態" * 300,
        NOW + timedelta(hours=1),
    )
    assert await session_repo.take_waiting("s1") is None


async def test_delete_and_missing(session_repo: SessionRepo) -> None:
    await save(session_repo, "s1")
    await session_repo.delete("s1")
    await session_repo.delete("nope")
    assert await session_repo.take_waiting("s1") is None


async def test_peek_does_not_take(session_repo: SessionRepo) -> None:
    await save(session_repo, "s1", "狀態")
    peeked = await session_repo.peek_waiting("s1")
    assert peeked is not None and peeked.state == "狀態"
    assert await session_repo.take_waiting("s1") is not None
    assert await session_repo.peek_waiting("s1") is None


async def test_save_removes_expired_rows(session_repo: SessionRepo) -> None:
    await save(session_repo, "old")  # NOW + 1 小時過期
    later = NOW + timedelta(hours=2)
    await session_repo.save(
        "new",
        status=WAITING,
        user_id=1,
        guild_id=None,
        place_id=2,
        state="{}",
        now=later,
        expires_at=later + timedelta(hours=1),
    )
    assert await session_repo.take_waiting("old") is None
    assert await session_repo.take_waiting("new") is not None


async def test_restart_pauses_running_and_keeps_card(session_repo: SessionRepo) -> None:
    await save(session_repo, "run", "第 1 步", RUNNING)
    await session_repo.set_card("run", 10, 20)
    await save(session_repo, "run", "第 2 步", RUNNING)  # 之後的存檔不蓋掉卡片位置
    await save(session_repo, "ask")
    later = NOW + timedelta(minutes=5)

    paused = await session_repo.pause_running(later, later + timedelta(hours=24))

    assert paused == [PausedSession("run", 1, "第 2 步", 10, 20)]
    assert await session_repo.peek_waiting("ask") is not None  # 等待回答的不動
    taken = await session_repo.take_paused("run")
    assert taken is not None and taken.expires_at == later + timedelta(hours=24)
    assert await session_repo.take_paused("run") is None  # 只能繼續一次


async def test_delete_running_keeps_waiting(session_repo: SessionRepo) -> None:
    await save(session_repo, "run", status=RUNNING)
    await save(session_repo, "ask")
    await session_repo.delete_running("run")
    await session_repo.delete_running("ask")
    assert await session_repo.pause_running(NOW, NOW) == []
    assert await session_repo.peek_waiting("ask") is not None


async def test_set_card_on_ended_session_does_nothing(session_repo: SessionRepo) -> None:
    await session_repo.set_card("gone", 10, 20)
    assert await session_repo.pause_running(NOW, NOW) == []
