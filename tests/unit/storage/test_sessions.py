from datetime import UTC, datetime, timedelta

from shield_ai.storage.sessions import SessionRepo

NOW = datetime(2026, 12, 7, tzinfo=UTC)


async def save(repo: SessionRepo, session_id: str, state: str = "{}") -> None:
    await repo.save_waiting(
        session_id,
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
    await session_repo.save_waiting(
        "new",
        user_id=1,
        guild_id=None,
        place_id=2,
        state="{}",
        now=later,
        expires_at=later + timedelta(hours=1),
    )
    assert await session_repo.take_waiting("old") is None
    assert await session_repo.take_waiting("new") is not None
