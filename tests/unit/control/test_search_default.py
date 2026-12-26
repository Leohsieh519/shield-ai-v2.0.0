"""預設的搜尋來源（#639）。"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.search_default import SearchDefault
from shield_ai.storage.access import AccessRepo


async def test_searxng_until_changed(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    default = SearchDefault(AccessRepo(db_sessions), switchable=True)
    assert await default.current() == "searxng"
    assert not await default.set("searxng", actor_id=1)
    assert await default.set("exa", actor_id=1)
    # 重啟後還在
    assert await SearchDefault(AccessRepo(db_sessions), switchable=True).exa_first()
    with pytest.raises(ValueError):
        await default.set("google", actor_id=1)  # type: ignore[arg-type]


async def test_unreadable_setting_keeps_searching() -> None:
    class Broken:
        async def runtime(self, keys: list[str]) -> dict[str, object]:
            raise OSError

    assert not await SearchDefault(Broken(), switchable=True).exa_first()  # type: ignore[arg-type]
