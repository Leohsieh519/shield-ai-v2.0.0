"""`fetch_url` 的內容審查（#691）：使用者貼的連結不能換一個工具就繞過審查。"""

from typing import Any

import pytest

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.inputs.attachments import Inputs
from shield_ai.inputs.files import InputFile
from shield_ai.safety import netguard
from shield_ai.safety.moderation.base import CategoryScore, ModerationUnavailable
from shield_ai.safety.moderation.categories import Category
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import ModerationEvent
from shield_ai.tools.base import ToolContext, ToolResult
from shield_ai.tools.builtin.fetch_url import FetchUrlArgs, make_fetch_url
from shield_ai.tools.builtin.read_attachment import ReadAttachmentArgs, make_read_attachment
from shield_ai.tools.pages import MAX_SESSIONS, PageCache
from shield_ai.tools.reviewing import LinkReview

CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))
URL = "https://a.tw/x"
BAD = "<p>" + "一般內容 " * 60 + "壞東西</p><a href='/y'>壞東西在這裡</a>"


class Guard:
    name = "stub"

    def __init__(self) -> None:
        self.broken = False
        self.seen: list[str] = []

    async def classify(self, text: str, *, response: str | None = None) -> tuple[Any, ...]:
        self.seen.append(text)
        if self.broken:
            raise ModerationUnavailable("x")
        return (CategoryScore(Category.MINORS, 1.0),) if "壞東西" in text else ()


class World:
    def __init__(self) -> None:
        self.guard = Guard()
        self.events: list[ModerationEvent] = []
        self.pages = PageCache()
        self.fetched: list[str] = []
        self.inputs = Inputs(None)  # type: ignore[arg-type]  # 不下載
        moderator = Moderator([self.guard])
        review = LinkReview(moderator, self, self.inputs, self.pages)
        self.fetch = make_fetch_url(None, self.pages, review=review)  # type: ignore[arg-type]
        self.attachment = make_read_attachment(self.inputs, moderator, None, self)

    def paste(self, url: str) -> None:
        self.inputs._files["s1"] = (InputFile(1, url, "text", 10, text="壞東西"),)

    async def record(self, event: ModerationEvent) -> None:
        self.events.append(event)

    async def cleared(self, user_id: int, content: str) -> bool:
        return False

    async def open(self, url: str = URL, **args: Any) -> ToolResult:
        result: ToolResult = await self.fetch.func(FetchUrlArgs(url=url, **args), CTX)
        return result


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()

    async def fetch(session: Any, url: str, **kwargs: Any) -> netguard.FetchResult:
        world.fetched.append(url)
        return netguard.FetchResult(url, 200, "text/html", BAD.encode())

    monkeypatch.setattr(netguard, "fetch", fetch)
    return world


async def test_blocks_urls_search_did_not_find(world: World) -> None:
    """沒寫 `https://`、之前回合貼的網址不在附件清單裡，一樣要審查。"""
    result = await world.open()
    assert result.is_error and "沒有通過審查" in result.content and "壞東西" not in result.content
    assert [(e.target, e.user_id, e.session_id) for e in world.events] == [("link", 1, "s1")]
    again = await world.open(offset=100)  # 這一回合不再讀，也不再寫事件
    assert again.is_error and len(world.events) == len(world.guard.seen) == len(world.fetched) == 1


async def test_search_results_are_not_reviewed(world: World) -> None:
    world.pages.add_searched("s1", [URL])
    assert "壞東西" in (await world.open(f"{URL}#top")).content and world.guard.seen == []


async def test_pasted_link_is_reviewed_even_if_search_found_it(world: World) -> None:
    world.paste(URL)
    world.pages.add_searched("s1", [URL])
    assert (await world.open()).is_error
    read = await world.attachment.func(ReadAttachmentArgs(id=1), CTX)
    assert read.is_error and len(world.events) == 1  # 兩個工具共用擋下的紀錄


async def test_blocked_attachment_cannot_be_opened_with_fetch_url(world: World) -> None:
    world.paste(URL)
    assert (await world.attachment.func(ReadAttachmentArgs(id=1), CTX)).is_error
    assert (await world.open()).is_error and world.fetched == [] and len(world.events) == 1


async def test_link_list_is_reviewed(world: World) -> None:
    listed = await world.open(links=True)
    assert listed.is_error and "壞東西在這裡" in world.guard.seen[0]


async def test_unavailable_review_gives_nothing(world: World) -> None:
    world.guard.broken = True
    result = await world.open()
    assert result == ToolResult("內容審查暫時無法使用，現在不能讀取網頁。", is_error=True)
    assert world.events == []
    world.guard.broken = False
    assert "沒有通過審查" in (await world.open()).content  # 恢復後照常審查


def test_forgets_oldest_turns() -> None:
    pages = PageCache()
    for n in range(MAX_SESSIONS + 1):
        pages.add_searched(f"s{n}", [URL])
    assert not pages.searched("s0", URL) and pages.searched("s1", URL)
