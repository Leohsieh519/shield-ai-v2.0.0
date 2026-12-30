"""image_gen / image_edit（#125）：提示詞審查（fail-closed）、備援、網址交給 Discord、修圖。"""

import dataclasses
import hashlib
from typing import Any

import pytest

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.inputs.attachments import Inputs
from shield_ai.inputs.files import InputFile
from shield_ai.providers.base import ProviderError
from shield_ai.safety import netguard
from shield_ai.safety.moderation.base import CategoryScore, ModerationUnavailable
from shield_ai.safety.moderation.categories import Action, Category
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import ModerationEvent
from shield_ai.tools.base import Risk, ToolContext, ToolResult
from shield_ai.tools.builtin.image_edit import ImageEditArgs, make_image_edit
from shield_ai.tools.builtin.image_gen import ImageGenArgs, make_image_gen

CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))
PNG = b"\x89PNG\r\n\x1a\nfake"


class Guard:
    name = "stub"

    def __init__(self, needle: str = "", *, broken: bool = False) -> None:
        self.needle, self.broken = needle, broken
        self.seen: list[str] = []

    async def classify(self, text: str, *, response: str | None = None) -> tuple[Any, ...]:
        self.seen.append(text)
        if self.broken:
            raise ModerationUnavailable("x")
        return (CategoryScore(Category.MINORS, 1.0),) if self.needle in text else ()


class Painter:
    def __init__(self, url: str = "https://cdn/a.png", error: ProviderError | None = None) -> None:
        self.url, self.error = url, error
        self.calls: list[tuple[str, str | None]] = []

    async def generate(self, prompt: str, *, image: str | None = None) -> str:
        self.calls.append((prompt, image))
        if self.error is not None:
            raise self.error
        return self.url


def _moderator(guard: Guard | None) -> Moderator | None:
    return Moderator([guard]) if guard else None


async def _gen(chain: list[Painter], guard: Guard | None = None, prompt: str = "貓") -> ToolResult:
    tool = make_image_gen(lambda: chain, _moderator(guard))
    assert tool.name == "image_gen" and tool.risk is Risk.WRITE
    return await tool.func(ImageGenArgs(prompt=prompt), CTX)


async def test_gen_attaches_provider_url() -> None:
    painter = Painter()
    result = await _gen([painter], Guard("禁"))
    assert not result.is_error and "https://cdn/a.png" not in result.content
    (file,) = result.files
    assert file.url == "https://cdn/a.png" and file.data is None
    assert painter.calls == [("貓", None)]


async def test_prompt_is_moderated_and_fails_closed() -> None:
    painter = Painter()
    blocked = await _gen([painter], Guard("禁"), prompt="禁止的東西")
    assert blocked.is_error and not blocked.files
    down = await _gen([painter], Guard(broken=True))
    assert down.is_error and "審查" in down.content
    assert painter.calls == []  # 沒通過審查就不送出


async def test_fail_open_passes_prompt_only_when_moderation_is_down() -> None:
    async def on() -> bool:
        return True

    painter = Painter()
    tool = make_image_gen(lambda: [painter], Moderator([Guard(broken=True)], fail_open=on))
    result = await tool.func(ImageGenArgs(prompt="貓"), CTX)
    assert not result.is_error and painter.calls == [("貓", None)]
    # 審查正常判定擋下的照擋
    tool = make_image_gen(lambda: [painter], Moderator([Guard("禁")], fail_open=on))
    blocked = await tool.func(ImageGenArgs(prompt="禁止的東西"), CTX)
    assert blocked.is_error and len(painter.calls) == 1


async def test_falls_back_on_retryable_error() -> None:
    first = Painter(error=ProviderError("HTTP 503", status=503, retryable=True))
    second = Painter("https://cdn/b.png")
    result = await _gen([first, second])
    assert [f.url for f in result.files] == ["https://cdn/b.png"]
    bad = Painter(error=ProviderError("HTTP 400", status=400, retryable=False))
    stopped = await _gen([bad, second])
    assert stopped.is_error and "HTTP 400" in stopped.content
    assert len(second.calls) == 1  # 不可重試的錯誤不換備援
    assert (await _gen([])).is_error


def _inputs(*files: InputFile) -> Inputs:
    inputs = Inputs(None)  # type: ignore[arg-type]  # 不下載
    inputs._files["s1"] = files
    return inputs


IMAGE = InputFile(
    1,
    "a.png",
    "image",
    12,
    media_type="image/png",
    url="https://cdn.discord/a.png",
    digest=hashlib.sha256(PNG).hexdigest(),
)


async def _edit(
    inputs: Inputs, painter: Painter, guard: Guard | None = None, **args: Any
) -> ToolResult:
    tool = make_image_edit(lambda: [painter], inputs, None, _moderator(guard))  # type: ignore[arg-type]
    return await tool.func(ImageEditArgs(**args), CTX)


async def test_edit_sends_source_as_data_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[str] = []

    async def fetch(session: Any, url: str, **kwargs: Any) -> netguard.FetchResult:
        fetched.append(url)
        return netguard.FetchResult(url, 200, "image/png", PNG)

    monkeypatch.setattr(netguard, "fetch", fetch)
    painter = Painter()
    result = await _edit(_inputs(IMAGE), painter, Guard("禁"), id=1, prompt="換成夜景")
    assert [f.url for f in result.files] == ["https://cdn/a.png"]
    assert fetched == ["https://cdn.discord/a.png"]
    (prompt, image) = painter.calls[0]
    assert prompt == "換成夜景" and image == "data:image/png;base64,iVBORw0KGgpmYWtl"


async def test_edit_only_uses_the_reviewed_image(monkeypatch: pytest.MonkeyPatch) -> None:
    """#691：審查之後被換掉的圖片、沒審查到的圖片都不能修。"""

    async def fetch(session: Any, url: str, **kwargs: Any) -> netguard.FetchResult:
        return netguard.FetchResult(url, 200, "image/png", PNG + b"swapped")

    monkeypatch.setattr(netguard, "fetch", fetch)
    painter = Painter()
    swapped = await _edit(_inputs(IMAGE), painter, id=1, prompt="x")
    assert swapped.is_error and "和審查時不一樣" in swapped.content
    unchecked = dataclasses.replace(IMAGE, digest="")
    withheld = await _edit(_inputs(unchecked), painter, id=1, prompt="x")
    assert withheld.is_error and "沒有經過圖片審查" in withheld.content
    assert painter.calls == []


async def test_edit_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(session: Any, url: str, **kwargs: Any) -> netguard.FetchResult:
        raise netguard.NetguardError("x")

    monkeypatch.setattr(netguard, "fetch", fail)
    painter = Painter()
    text = InputFile(2, "a.txt", "text", 3, text="abc")
    inputs = _inputs(IMAGE, text)
    missing = await _edit(_inputs(), painter, id=1, prompt="x")
    assert missing.is_error and "上傳" in missing.content
    not_image = await _edit(inputs, painter, id=2, prompt="x")
    assert not_image.is_error and "不是" in not_image.content
    blocked = await _edit(inputs, painter, Guard("禁"), id=1, prompt="禁")
    assert blocked.is_error
    download = await _edit(inputs, painter, id=1, prompt="x")
    assert download.is_error and "下載失敗" in download.content
    assert painter.calls == []


async def test_blocked_prompt_is_recorded() -> None:
    """生圖提示詞被擋時寫入審查事件（#138）；記錄失敗照樣擋下。"""
    events: list[ModerationEvent] = []

    class Log:
        broken = False

        async def record(self, event: ModerationEvent) -> None:
            if self.broken:
                raise OSError("database is locked")
            events.append(event)

        async def cleared(self, user_id: int, content: str) -> bool:
            return False

    log = Log()
    tool = make_image_gen(lambda: [Painter()], Moderator([Guard("禁")]), log)
    assert (await tool.func(ImageGenArgs(prompt="禁止的東西"), CTX)).is_error
    (event,) = events
    assert (event.user_id, event.channel_id, event.session_id) == (1, 2, "s1")
    assert (event.target, event.content, event.verdict.action) == (
        "image_prompt",
        "禁止的東西",
        Action.BLOCK,
    )
    log.broken = True
    assert (await tool.func(ImageGenArgs(prompt="禁止的東西"), CTX)).is_error
    assert (await tool.func(ImageGenArgs(prompt="貓"), CTX)).files  # 放行的不記錄
    assert len(events) == 1
