"""收到訊息時下載附件：用本機測試伺服器代替 Discord CDN，不打外部網路。"""

from collections.abc import AsyncIterator, Callable

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from shield_ai.agent.inbound import AttachmentRef, InboundMessage, Scope, UserRef
from shield_ai.inputs.attachments import DOWNLOAD_FAILED, Inputs
from shield_ai.inputs.files import IMAGE_TOO_BIG, MAX_BYTES, MAX_FILES, TOO_BIG, TOO_MANY
from shield_ai.safety import netguard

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


async def test_image_keeps_url_not_bytes(base: str, session: aiohttp.ClientSession) -> None:
    # image_edit 要用時才重新下載原圖（#125）；文字附件不留網址
    inputs = Inputs(session)
    await inputs.prepare("s1", _inbound("", _ref(f"{base}/p.png"), _ref(f"{base}/a.txt")))
    image, text = inputs.get("s1", 1), inputs.get("s1", 2)
    assert image is not None and image.kind == "image" and image.url == f"{base}/p.png"
    assert text is not None and text.url == ""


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
