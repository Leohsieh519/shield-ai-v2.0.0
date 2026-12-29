"""回答的全部來源（#660）。"""

from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.sources import SourceRepo

NOW = datetime(2026, 12, 29, tzinfo=UTC)


async def test_sources_are_kept_as_long_as_conversations(
    migrated_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repo = SourceRepo(migrated_sessions)
    urls = ["https://b.tw/", "https://a.tw/"]
    for user_id in (1, 2):
        for days in (1, 10, 40):
            await repo.save(f"{user_id}-{days}", user_id, urls, NOW - timedelta(days=days))
    # 1 用預設 30 天、2 選 7 天
    assert await repo.purge(NOW, days=30, shorter={2: 7}) == 1 + 2
    assert await repo.get("1-10") == await repo.get("2-1") == tuple(urls)
    assert await repo.get("1-40") == await repo.get("2-10") == await repo.get("沒有") == ()
