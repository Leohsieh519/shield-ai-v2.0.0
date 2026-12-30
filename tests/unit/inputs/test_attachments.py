"""收到訊息時下載附件：用本機測試伺服器代替 Discord CDN，不打外部網路。"""

import hashlib
from collections.abc import AsyncIterator, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.agent.inbound import AttachmentRef, InboundMessage, Scope, UserRef
from shield_ai.inputs.attachments import CLEARED, DOWNLOAD_FAILED, Inputs
from shield_ai.inputs.files import (
    IMAGE_READY,
    IMAGE_TOO_BIG,
    MAX_BYTES,
    MAX_FILES,
    TOO_BIG,
    TOO_MANY,
)
from shield_ai.providers.base import ImagePart
from shield_ai.safety import netguard
from shield_ai.safety.moderation.base import CategoryScore, ModerationUnavailable
from shield_ai.safety.moderation.categories import Action, Category
from shield_ai.safety.moderation.moderator import IMAGE_BLOCKED, IMAGE_UNAVAILABLE, Moderator
from shield_ai.storage.conversations import StoredAttachment

FILES = {
    "/a.txt": "第一行\n第二行".encode(),
    "/big": b"x" * 100,
    "/p.png": b"\x89PNG\r\n\x1a\n",
}


@pytest.fixture(autouse=True)
def trust_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    original = netguard._is_public
    monkeypatch.setattr(netguard, "_is_public", lambda a: a == "127.0.0.1" or original(a))


@pytest.fixture
async def base() -> AsyncIterator[str]:
    async def serve(request: web.Request) -> web.Response:
        body = FILES.get(request.path)
        return web.Response(body=body) if body is not None else web.Response(status=404)

    app = web.Application()
    app.router.add_get("/{name}", serve)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    yield f"http://127.0.0.1:{server.port}"
    await server.close()


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with netguard.create_session() as s:
        yield s


def _inbound(text: str, *refs: AttachmentRef) -> InboundMessage:
    return InboundMessage(
        platform="discord",
        user=UserRef(1, "u"),
        scope=Scope(channel_id=2),
        text=text,
        attachments=refs,
    )


def _ref(url: str, size: int = 10, content_type: str | None = None) -> AttachmentRef:
    return AttachmentRef(id=1, filename="報告.txt", size=size, url=url, content_type=content_type)


async def test_prepare_downloads_and_lists(base: str, session: aiohttp.ClientSession) -> None:
    inputs = Inputs(session)
    inbound = await inputs.prepare("s1", _inbound("幫我摘要", _ref(f"{base}/a.txt")))
    assert inbound.text == (
        "幫我摘要\n\n使用者這次附上的檔案（內容用 read_attachment 讀取）：\n"
        "[附件 1] 報告.txt（文字，7 字，1 KB）"
    )
    file = inputs.get("s1", 1)
    assert file is not None and file.text == "第一行\n第二行"
    assert inputs.get("s1", 2) is None and inputs.get("other", 1) is None
    inputs.drop("s1")
    assert inputs.get("s1", 1) is None


async def test_upload_while_waiting_appends_to_same_turn(
    base: str, session: aiohttp.ClientSession
) -> None:
    # ask_user 的 file 題型：同一回合再上傳，接在原本的附件後面、編號接著排（#265）
    inputs = Inputs(session)
    await inputs.prepare("s1", _inbound("幫我摘要", _ref(f"{base}/a.txt")))
    answer = await inputs.prepare("s1", _inbound("", _ref(f"{base}/a.txt")))
    assert answer.text == (
        "使用者這次附上的檔案（內容用 read_attachment 讀取）：\n"
        "[附件 2] 報告.txt（文字，7 字，1 KB）"
    )
    assert inputs.get("s1", 1) is not None and inputs.get("s1", 2) is not None


async def test_pdf_is_extracted(
    base: str,
    session: aiohttp.ClientSession,
    make_pdf: Callable[..., bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(FILES, "/r.pdf", make_pdf("Quarterly report"))
    inputs = Inputs(session)
    inbound = await inputs.prepare("s1", _inbound("", _ref(f"{base}/r.pdf")))
    assert "[附件 1] 報告.txt（PDF，1 頁，" in inbound.text
    file = inputs.get("s1", 1)
    assert file is not None and "Quarterly report" in file.text
    assert inputs.unprocessed("s1") == ()
    # 存進對話時帶著每頁的位置，之後的回合讀回來還能用 `page`
    (saved,) = inputs.to_store("s1")
    assert (saved.kind, saved.pages) == ("pdf", file.pages) and file.pages


async def test_stored_pdf_keeps_pages(session: aiohttp.ClientSession) -> None:
    class PdfMemory:
        async def attachment(self, user_id: int, scope: Scope, seq: int) -> StoredAttachment | None:
            return StoredAttachment(1, "a.pdf", "pdf", 9, "〔第 1 頁〕\n甲\n\n", pages=(0,))

    memory: Any = PdfMemory()
    old = await Inputs(session, memory=memory).stored(1, Scope(channel_id=2), 1)
    assert old is not None and (old.kind, old.pages) == ("pdf", (0,))


async def test_image_keeps_url_not_bytes(base: str, session: aiohttp.ClientSession) -> None:
    # image_edit 要用時才重新下載原圖（#125）；文字附件不留網址
    inputs = Inputs(session)
    await inputs.prepare("s1", _inbound("", _ref(f"{base}/p.png"), _ref(f"{base}/a.txt")))
    image, text = inputs.get("s1", 1), inputs.get("s1", 2)
    assert image is not None and image.kind == "image" and image.url == f"{base}/p.png"
    assert image.data == b""
    assert text is not None and text.url == ""


class ImageGuard:
    name = "guard"

    def __init__(self, scores: tuple[CategoryScore, ...] | Exception) -> None:
        self.scores = scores

    async def classify(self, text: str, *, response: str | None = None) -> Any:
        return ()

    async def classify_image(self, media_type: str, data: bytes) -> tuple[CategoryScore, ...]:
        if isinstance(self.scores, Exception):
            raise self.scores
        return self.scores


async def test_allowed_image_is_kept_for_this_turn(
    base: str, session: aiohttp.ClientSession
) -> None:
    moderator = Moderator([ImageGuard(())], [ImageGuard(())])
    inputs = Inputs(session, moderator=moderator)
    inbound = await inputs.prepare("s1", _inbound("看圖", _ref(f"{base}/p.png")))
    assert f"；{IMAGE_READY}）" in inbound.text and inputs.unprocessed("s1") == ()
    assert inputs.take_images("s1") == ((1, ImagePart("image/png", FILES["/p.png"])),)
    file = inputs.get("s1", 1)
    assert file is not None and file.digest == hashlib.sha256(FILES["/p.png"]).hexdigest()
    # 取走後就不在了（不留到之後的回合）
    assert inputs.take_images("s1") == ()


async def test_blocked_or_unchecked_image_is_withheld(
    base: str, session: aiohttp.ClientSession
) -> None:
    blocked = (CategoryScore(Category.MINORS, 1.0),)
    for guard, kind, note in (
        (ImageGuard(blocked), "unsupported", IMAGE_BLOCKED),
        (ImageGuard(ModerationUnavailable("down")), "image", IMAGE_UNAVAILABLE),
    ):
        inputs = Inputs(session, moderator=Moderator([guard], [guard]))
        await inputs.prepare("s1", _inbound("", _ref(f"{base}/p.png")))
        file = inputs.get("s1", 1)
        assert file is not None and (file.kind, file.note) == (kind, note)
        assert file.digest == ""  # 沒審過的 `image_edit` 不能用（#691）
        assert inputs.take_images("s1") == ()
        assert inputs.unprocessed("s1") == (f"附件 1 未處理：{note}",)
        # 只有判定 block 的交給 Agent 寫審查事件；審查失敗不是違規
        rejected = inputs.take_blocked("s1")
        image = ImagePart("image/png", FILES["/p.png"])
        assert [(i, v.action) for i, v in rejected] == (
            [(image, Action.BLOCK)] if kind == "unsupported" else []
        )
        assert inputs.take_blocked("s1") == ()


async def test_image_marked_false_positive_passes(
    base: str, session: aiohttp.ClientSession
) -> None:
    """#691：人工標成誤判的同一張圖放行；這次判成兒少、查不到紀錄時照樣擋下。"""
    asked: list[tuple[int, str]] = []

    async def released(user_id: int, digest: str) -> bool:
        asked.append((user_id, digest))
        return True

    async def broken(user_id: int, digest: str) -> bool:
        raise RuntimeError

    for category, check, passes in (
        (Category.THREAT, released, True),
        (Category.MINORS, released, False),
        (Category.THREAT, broken, False),
    ):
        guard = ImageGuard((CategoryScore(category, 1.0),))
        moderator = Moderator([guard], [guard])
        inputs = Inputs(session, moderator=moderator, image_cleared=check)
        await inputs.prepare("s1", _inbound("看圖", _ref(f"{base}/p.png")))
        assert bool(inputs.take_images("s1")) is passes
        assert bool(inputs.take_blocked("s1")) is not passes
        file = inputs.get("s1", 1)
        assert file is not None and bool(file.digest) is passes  # 放行的也能修圖
    digest = hashlib.sha256(FILES["/p.png"]).hexdigest()
    assert asked == [(_inbound("").user.id, digest)]


async def test_fail_open_keeps_image_only_when_image_moderation_is_down(
    base: str, session: aiohttp.ClientSession
) -> None:
    async def on() -> bool:
        return True

    down = ImageGuard(ModerationUnavailable("down"))
    inputs = Inputs(session, moderator=Moderator([down], [down], on))
    await inputs.prepare("s1", _inbound("看圖", _ref(f"{base}/p.png")))
    assert inputs.take_images("s1") == ((1, ImagePart("image/png", FILES["/p.png"])),)
    assert inputs.take_blocked("s1") == ()  # 不是違規，也沒有審查事件
    # 判定擋下的照擋
    blocked = ImageGuard((CategoryScore(Category.MINORS, 1.0),))
    inputs = Inputs(session, moderator=Moderator([blocked], [blocked], on))
    await inputs.prepare("s2", _inbound("", _ref(f"{base}/p.png")))
    assert inputs.take_images("s2") == ()
    assert [v.action for _, v in inputs.take_blocked("s2")] == [Action.BLOCK]


async def test_limits_and_failures(base: str, session: aiohttp.ClientSession) -> None:
    inputs = Inputs(session)
    refs = [
        _ref(f"{base}/big", size=MAX_BYTES + 1),  # Discord 回報的大小就超過：不下載
        _ref(f"{base}/big", size=6 * 1024 * 1024, content_type="image/png"),
        _ref(f"{base}/missing"),
        *[_ref(f"{base}/a.txt")] * MAX_FILES,
    ]
    inbound = await inputs.prepare("s1", _inbound("", *refs))
    notes = [inputs.get("s1", i).note for i in range(1, len(refs) + 1)]  # type: ignore[union-attr]
    assert notes[:3] == [TOO_BIG, IMAGE_TOO_BIG, DOWNLOAD_FAILED]
    assert notes[MAX_FILES:] == [TOO_MANY] * (len(refs) - MAX_FILES)
    assert inbound.text.startswith("使用者這次附上的檔案")  # 沒有打字時只有附件清單


async def test_keeps_only_recent_sessions(base: str, session: aiohttp.ClientSession) -> None:
    inputs = Inputs(session, max_sessions=2)
    for sid in ("s1", "s2", "s3"):
        await inputs.prepare(sid, _inbound("", _ref(f"{base}/a.txt")))
    assert inputs.get("s1", 1) is None
    assert inputs.get("s3", 1) is not None


class FakeMemory:
    """目前對話已經有 3 個附件：附件 1 還在、附件 2 超過上限被清掉。"""

    async def next_attachment_seq(self, user_id: int, scope: Scope) -> int:
        return 4

    async def attachment(self, user_id: int, scope: Scope, seq: int) -> StoredAttachment | None:
        stored = {
            1: StoredAttachment(1, "舊.csv", "text", 9, "a,b\n", media_type="text/csv"),
            2: StoredAttachment(2, "大.txt", "text", 9, None),
        }
        return stored.get(seq)


async def test_numbering_continues_from_conversation(
    base: str, session: aiohttp.ClientSession
) -> None:
    memory: Any = FakeMemory()
    inputs = Inputs(session, memory=memory)
    refs = (_ref(f"{base}/a.txt"), _ref(f"{base}/p.png"))
    inbound = await inputs.prepare("s1", _inbound("", *refs))
    assert "[附件 4] 報告.txt（文字" in inbound.text and "[附件 5] 報告.txt（圖片" in inbound.text
    text, image = inputs.get("s1", 4), inputs.get("s1", 5)
    assert text is not None and image is not None and inputs.get("s1", 1) is None
    # 只存讀得到文字的附件
    assert inputs.to_store("s1") == (
        StoredAttachment(4, "報告.txt", "text", text.size, "第一行\n第二行"),
    )
    old = await inputs.stored(1, Scope(channel_id=2), 1)
    assert old is not None and (old.index, old.kind, old.text) == (1, "text", "a,b\n")
    assert old.media_type == "text/csv"
    cleared = await inputs.stored(1, Scope(channel_id=2), 2)
    assert cleared is not None and (cleared.kind, cleared.note) == ("unsupported", CLEARED)
    assert await inputs.stored(1, Scope(channel_id=2), 3) is None
    # 無痕不讀對話紀錄：從 1 編號
    hidden = await inputs.prepare("s2", _inbound("", _ref(f"{base}/a.txt")), incognito=True)
    assert "[附件 1]" in hidden.text
