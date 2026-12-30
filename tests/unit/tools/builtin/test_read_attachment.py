"""read_attachment：分段讀、標記為不可信、讀出的文字要審查。"""

import os
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.control.access import Role
from shield_ai.control.moderation import ViolationRecorder, hash_key
from shield_ai.inputs.attachments import Inputs
from shield_ai.inputs.files import CSV, InputFile
from shield_ai.memory.incognito import Incognito
from shield_ai.safety.moderation.base import CategoryScore, ModerationUnavailable
from shield_ai.safety.moderation.categories import Category
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import ModerationEvent, Penalty, penalty_reply
from shield_ai.storage.models import Blacklist
from shield_ai.storage.models import ModerationEvent as Row
from shield_ai.storage.moderation import ModerationRepo
from shield_ai.tools.base import Risk, ToolContext, ToolResult
from shield_ai.tools.builtin.read_attachment import (
    CSV_PREVIEW_ROWS,
    ReadAttachmentArgs,
    make_read_attachment,
)
from shield_ai.tools.passages import PAGE_CHARS

CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))


class Guard:
    name = "stub"

    def __init__(
        self, needle: str = "", *, broken: bool = False, category: Category = Category.MINORS
    ) -> None:
        self.needle = needle
        self.broken = broken
        self.category = category
        self.seen: list[str] = []

    async def classify(self, text: str, *, response: str | None = None) -> tuple[Any, ...]:
        self.seen.append(text)
        if self.broken:
            raise ModerationUnavailable("x")
        if self.needle and self.needle in text:
            return (CategoryScore(self.category, 1.0),)
        return ()


def _inputs(*files: InputFile) -> Inputs:
    inputs = Inputs(None)  # type: ignore[arg-type]  # 不下載
    inputs._files["s1"] = files
    return inputs


class Violations:
    def __init__(self, penalty: Penalty | None = None) -> None:
        self.events: list[ModerationEvent] = []
        self.penalty = penalty

    async def record(self, event: ModerationEvent) -> Penalty | None:
        self.events.append(event)
        return self.penalty

    released: str | None = None
    """人工標成誤判的內容（#598）。"""

    async def cleared(self, user_id: int, content: str) -> bool:
        return content == self.released


async def _read(
    inputs: Inputs,
    guard: Guard | None = None,
    incognito: Incognito | None = None,
    violations: Violations | None = None,
    **args: Any,
) -> ToolResult:
    moderator = Moderator([guard]) if guard else None
    tool = make_read_attachment(inputs, moderator, incognito, violations)
    return await tool.func(ReadAttachmentArgs(**args), CTX)


async def test_reads_in_pages_as_untrusted() -> None:
    text = "甲" * PAGE_CHARS + "乙" * 10
    inputs = _inputs(InputFile(1, "報告.txt", "text", 100, text=text))
    first = await _read(inputs, id=1)
    assert first.content.startswith('<untrusted_content source="附件 1：報告.txt">')
    assert f"用 offset={PAGE_CHARS} 讀下一段" in first.content
    second = await _read(inputs, id=1, offset=PAGE_CHARS)
    assert "乙" * 10 in second.content and "offset=" not in second.content
    beyond = await _read(inputs, id=1, offset=PAGE_CHARS + 10)
    assert beyond.is_error


async def test_found_passages_are_moderated() -> None:
    """`find` 挑出來的段落和照順序讀的一樣要審查，擋下後不再讀這個附件。"""
    text = "一般內容。\n\n" * 3000 + "柯基犬 壞東西"
    guard = Guard("壞東西")
    allowed = await _read(_inputs(InputFile(1, "a.txt", "text", 10, text=text)), Guard(), id=1,
                          find="柯基犬")  # fmt: skip
    assert "柯基犬 壞東西" in allowed.content and "只有開頭和相關的段落" in allowed.content
    inputs = _inputs(InputFile(1, "a.txt", "text", 10, text=text))
    blocked = await _read(inputs, guard, id=1, find="柯基犬")
    assert blocked.is_error and "壞東西" not in blocked.content
    assert "柯基犬 壞東西" in guard.seen[0]
    assert "已停止讀取" in (await _read(inputs, guard, id=1)).content


async def test_missing_and_unreadable() -> None:
    inputs = _inputs(InputFile(1, "a.zip", "unsupported", 10, note="壓縮檔不支援"))
    missing = await _read(inputs, id=2)
    assert missing.is_error and "重新上傳" in missing.content
    unreadable = await _read(inputs, id=1)
    assert unreadable.is_error and "壓縮檔不支援" in unreadable.content


async def test_page_is_moderated() -> None:
    inputs = _inputs(InputFile(1, "a.txt", "text", 10, text="一般內容 壞東西"))
    guard = Guard("壞東西")
    blocked = await _read(inputs, guard, id=1)
    assert blocked.is_error and "壞東西" not in blocked.content
    assert guard.seen == ["一般內容 壞東西"]
    fresh = _inputs(InputFile(1, "a.txt", "text", 10, text="一般內容 壞東西"))
    assert not (await _read(fresh, Guard(), id=1)).is_error


async def test_blocked_page_is_recorded_as_input() -> None:
    """附件被擋下時寫入審查事件（`target=input`，#138）；觸發冷卻時請模型轉告使用者。"""
    inputs = _inputs(InputFile(1, "a.txt", "text", 10, text="一般內容 壞東西"))
    log = Violations()
    await _read(inputs, Guard("壞東西"), violations=log, id=1)
    [event] = log.events
    assert (event.user_id, event.channel_id, event.session_id) == (1, 2, "s1")
    assert (event.target, event.content) == ("input", "一般內容 壞東西")

    penalty = Penalty(datetime(2026, 12, 11, tzinfo=UTC))
    inputs = _inputs(InputFile(1, "a.txt", "text", 10, text="一般內容 壞東西"))
    cooled = await _read(inputs, Guard("壞東西"), violations=Violations(penalty), id=1)
    assert cooled.is_error and penalty_reply(penalty) in cooled.content
    allowed = Violations()
    inputs = _inputs(InputFile(1, "a.txt", "text", 10, text="一般內容 壞東西"))
    await _read(inputs, Guard(), violations=allowed, id=1)
    assert allowed.events == []

    # 人工標成誤判的同一段內容：可以讀，不再寫事件（#598）
    log.released = "一般內容 壞東西"
    inputs = _inputs(InputFile(1, "a.txt", "text", 10, text="一般內容 壞東西"))
    read = await _read(inputs, Guard("壞東西"), violations=log, id=1)
    assert not read.is_error and len(log.events) == 1


async def test_blocked_link_is_not_what_he_wrote() -> None:
    inputs = _inputs(InputFile(1, "Https://a.tw/x", "text", 10, text="壞東西"))
    log = Violations()
    blocked = await _read(inputs, Guard("壞東西"), violations=log, id=1)
    assert [e.target for e in log.events] == ["link"]
    assert blocked.is_error and "沒有通過審查" in blocked.content


async def test_blocked_attachment_stops_for_this_turn() -> None:
    """同一回合某個附件有一頁被擋下後不再讀它：每個附件每回合最多一筆事件、算一次（#138）。"""
    text = "壞" * PAGE_CHARS * 3
    inputs = _inputs(
        InputFile(1, "a.txt", "text", 10, text=text),
        InputFile(2, "b.txt", "text", 10, text=text),
    )
    guard, log = Guard("壞"), Violations()
    await _read(inputs, guard, violations=log, id=1)
    for offset in (PAGE_CHARS, PAGE_CHARS * 2):
        again = await _read(inputs, guard, violations=log, id=1, offset=offset)
        assert again == ToolResult("附件 1 的內容不符合使用規範，已停止讀取。", is_error=True)
    assert len(guard.seen) == 1 and len(log.events) == 1  # 不再審查、不再寫事件

    # 同一回合的其他附件照樣審查與記錄
    await _read(inputs, guard, violations=log, id=2)
    assert len(guard.seen) == 2 and [e.content[:1] for e in log.events] == ["壞", "壞"]

    # 新回合同一個編號可以再讀（回合結束時跟著附件一起丟掉）
    inputs.drop("s1")
    inputs._files["s1"] = (InputFile(1, "a.txt", "text", 10, text="正常"),)
    assert not (await _read(inputs, guard, violations=log, id=1)).is_error


async def test_moderation_unavailable_fails_closed() -> None:
    inputs = _inputs(InputFile(1, "a.txt", "text", 10, text="內容"))
    result = await _read(inputs, Guard(broken=True), id=1)
    assert result == ToolResult("內容審查暫時無法使用，現在不能讀取附件。", is_error=True)


def test_spec() -> None:
    spec = make_read_attachment(_inputs(), None)
    assert spec.name == "read_attachment" and spec.risk is Risk.NONE
    assert spec.args_model.model_json_schema()["required"] == ["id"]


@pytest.mark.parametrize("bad", [{"id": 0}, {"id": 1, "offset": -1}])
def test_args_validation(bad: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        ReadAttachmentArgs(**bad)


async def test_csv_starts_with_header_and_first_rows() -> None:
    rows = "".join(f"{i},x\n" for i in range(100))
    text = "id,name\n" + rows
    inputs = _inputs(InputFile(1, "a.csv", "text", 100, media_type=CSV, text=text))
    first = await _read(inputs, id=1)
    end = len("id,name\n") + len("".join(f"{i},x\n" for i in range(CSV_PREVIEW_ROWS)))
    assert f"19,x\n\n\n（這是欄位名稱與前 {CSV_PREVIEW_ROWS} 列。）" in first.content
    assert "20,x" not in first.content and f"用 offset={end} 讀下一段" in first.content
    rest = await _read(inputs, id=1, offset=end)
    assert rest.content.split(">\n", 1)[1].startswith("20,x")


async def test_reads_earlier_turn_from_conversation() -> None:
    old = InputFile(1, "舊.txt", "text", 10, text="上一回合的內容")
    inputs = _inputs(InputFile(2, "a.txt", "text", 10, text="這回合"))

    async def stored(user_id: int, scope: Scope, index: int) -> InputFile | None:
        return old if (user_id, index) == (1, 1) else None

    inputs.stored = stored  # type: ignore[method-assign]
    guard = Guard()
    found = await _read(inputs, guard, id=1)
    assert found.content.startswith('<untrusted_content source="附件 1：舊.txt">')
    assert guard.seen == ["上一回合的內容"]  # 之前的附件一樣要審查
    hidden = Incognito()
    hidden.toggle(1)
    assert (await _read(inputs, incognito=hidden, id=1)).is_error  # 無痕不讀對話紀錄


async def test_pdf_reads_from_page() -> None:
    text = "〔第 1 頁〕\n甲\n\n〔第 2 頁〕\n乙\n\n"
    pdf = InputFile(1, "a.pdf", "pdf", 100, text=text, pages=(0, len(text) // 2))
    inputs = _inputs(pdf, InputFile(2, "a.txt", "text", 10, text="內容"))
    whole = await _read(inputs, id=1)
    assert "〔第 1 頁〕\n甲" in whole.content and whole.content.startswith("<untrusted_content")
    second = await _read(inputs, id=1, page=2, offset=1)  # page 優先於 offset
    assert second.content.split(">\n", 1)[1].startswith("〔第 2 頁〕\n乙")
    beyond = await _read(inputs, id=1, page=3)
    assert beyond.is_error and "只讀得到 2 頁" in beyond.content
    not_pdf = await _read(inputs, id=2, page=1)
    assert not_pdf.is_error and "沒有分頁" in not_pdf.content


async def test_rereading_blocked_attachment_does_not_cool_down(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """連讀同一個附件 3 頁：只有第 1 頁送審、寫 1 筆事件，不會湊滿 3 次被自動冷卻。"""

    async def user(user_id: int) -> Role:
        return Role.USER

    key = os.urandom(32)
    recorder = ViolationRecorder(
        ModerationRepo(db_sessions, master_key=key), hash_key=hash_key(key), role=user
    )
    inputs = _inputs(InputFile(1, "a.txt", "text", 10, text="壞" * PAGE_CHARS * 3))
    # 用 hate：minors 一次就會冷卻，測不出次數
    guard = Guard("壞", category=Category.HATE)
    tool = make_read_attachment(inputs, Moderator([guard]), None, recorder)
    for offset in (0, PAGE_CHARS, PAGE_CHARS * 2):
        assert (await tool.func(ReadAttachmentArgs(id=1, offset=offset), CTX)).is_error
    async with db_sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Row)) == 1
        assert await session.scalar(select(func.count()).select_from(Blacklist)) == 0
