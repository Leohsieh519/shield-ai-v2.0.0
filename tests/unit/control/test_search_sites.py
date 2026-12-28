"""搜尋來源的順序（#657）。"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.control.search_sites import SearchSites, parse_domains
from shield_ai.storage.access import AccessRepo
from shield_ai.tools.sites import SiteOrder

ORDER = SiteOrder(first=("news.example",), blocked=("state.example",))


async def test_saved_and_unchanged(db_sessions: async_sessionmaker[AsyncSession]) -> None:
    sites = SearchSites(AccessRepo(db_sessions))
    assert await sites.order() == SiteOrder()
    assert not await sites.set(SiteOrder(), actor_id=1)
    assert await sites.set(ORDER, actor_id=1) and not await sites.set(ORDER, actor_id=1)
    assert await SearchSites(AccessRepo(db_sessions)).order() == ORDER  # 重啟後還在
    with pytest.raises(ValueError, match=r"a\.example"):
        await sites.set(SiteOrder(first=("a.example",), last=("a.example",)), actor_id=1)


async def test_unreadable_setting_keeps_the_last_one(
    db_sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """讀不到時不能變成沒有設定：不使用的來源會跑出來。"""
    repo = AccessRepo(db_sessions)
    sites = SearchSites(repo)
    await sites.set(ORDER, actor_id=1)
    await sites.order()

    async def broken(keys: list[str]) -> dict[str, object]:
        raise OSError

    monkeypatch.setattr(repo, "runtime", broken)
    assert await sites.order() == ORDER


def test_parse_domains() -> None:
    text = "https://www.A.example/x?y=1\n b.example, cn、b.example\n\n.c.example."
    assert parse_domains(text) == ("a.example", "b.example", "cn", "c.example")
    assert parse_domains("  ") == ()
    with pytest.raises(ValueError, match="中央社"):
        parse_domains("a.example\n中央社")


def test_longest_domain_wins() -> None:
    order = SiteOrder(first=("good.example.cn",), last=("cn",), blocked=("example.cn",))
    tiers = {
        "https://good.example.cn/1": "first",
        "http://www.example.cn:8080/1": "blocked",
        "https://other.cn/1": "last",
        "https://notexample.com/1": None,
        "https://cn.example.com/1": None,
    }
    assert {url: order.tier(url) for url in tiers} == tiers
