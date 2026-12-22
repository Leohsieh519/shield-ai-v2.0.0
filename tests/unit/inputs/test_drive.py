"""Google 雲端公開連結：用本機測試伺服器代替 Drive API，不打外部網路。"""

import json
from collections.abc import AsyncIterator

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from structlog.testing import capture_logs

from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.inputs.attachments import Inputs
from shield_ai.inputs.drive import (
    DENIED,
    FAILED,
    FIRST_SHEET,
    FOLDER,
    FOLDER_ID,
    NOT_SHARED,
    UNSUPPORTED,
    Drive,
    file_id,
)
from shield_ai.inputs.files import CSV, MAX_BYTES, PDF_BROKEN, TOO_BIG, InputFile
from shield_ai.inputs.links import FETCH_FAILED
from shield_ai.safety import netguard

KEY = "test-google-key"
APPS = "application/vnd.google-apps."
DOC, SHEET, SLIDES, PDF, TXT, FORM, BIG, BROKEN, PRIVATE = (c * 25 for c in "abcdefghi")
META = {
    DOC: {"name": "會議紀錄", "mimeType": f"{APPS}document"},
    SHEET: {"name": "預算表", "mimeType": f"{APPS}spreadsheet"},
    SLIDES: {"name": "簡報", "mimeType": f"{APPS}presentation"},
    PDF: {"name": "報告.pdf", "mimeType": "application/pdf", "size": "9"},
    TXT: {"name": "data.csv", "mimeType": "text/csv", "size": "8"},
    FORM: {"name": "問卷", "mimeType": f"{APPS}form"},
    BIG: {"name": "大檔.bin", "mimeType": "application/octet-stream", "size": str(MAX_BYTES + 1)},
    BROKEN: {"name": "壞掉", "mimeType": f"{APPS}document"},
}
EXPORTS = {(DOC, "text/plain"): "﻿議程".encode(), (SHEET, CSV): b"a,b\n1,2\n"}
MEDIA = {PDF: b"%PDF-1.7", TXT: b"a,b\n1,2\n"}


@pytest.fixture(autouse=True)
def trust_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    original = netguard._is_public
    monkeypatch.setattr(netguard, "_is_public", lambda a: a == "127.0.0.1" or original(a))


@pytest.fixture
async def base() -> AsyncIterator[str]:
    async def meta(request: web.Request) -> web.Response:
        assert request.query["key"] == KEY
        file_id = request.match_info["id"]
        if request.query.get("alt") == "media":
            return web.Response(body=MEDIA[file_id])
        if file_id not in META:
            return web.Response(status=404)
        return web.json_response(META[file_id])

    async def export(request: web.Request) -> web.Response:
        assert request.query["key"] == KEY
        body = EXPORTS.get((request.match_info["id"], request.query["mimeType"]))
        return web.Response(body=body) if body is not None else web.Response(status=500)

    app = web.Application()
    app.router.add_get("/files/{id}", meta)
    app.router.add_get("/files/{id}/export", export)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    yield f"http://127.0.0.1:{server.port}/files"
    await server.close()


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with netguard.create_session() as s:
        yield s


def _inbound(text: str) -> InboundMessage:
    return InboundMessage("discord", UserRef(1, "u"), Scope(channel_id=2), text)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"https://drive.google.com/file/d/{PDF}/view?usp=sharing", PDF),
        (f"https://docs.google.com/document/d/{DOC}/edit#heading=h.1", DOC),
        (f"https://docs.google.com/spreadsheets/d/{SHEET}/edit#gid=0", SHEET),
        (f"https://docs.google.com/presentation/d/{SLIDES}/edit", SLIDES),
        (f"https://docs.google.com/document/u/0/d/{DOC}/edit", DOC),  # 登入多個 Google 帳號
        (f"https://drive.google.com/file/u/1/d/{PDF}/view", PDF),
        (f"https://drive.google.com/open?id={PDF}", PDF),
        (f"https://drive.google.com/drive/u/0/folders/{PDF}", FOLDER_ID),
        ("https://docs.google.com/document/d/e/2PACX-1vT/pub", None),  # 發布到網路的網頁
        (f"https://example.com/file/d/{PDF}", None),
    ],
)
def test_file_id(url: str, expected: str | None) -> None:
    assert file_id(url) == expected


async def _load(base: str, session: aiohttp.ClientSession, drive_id: str) -> InputFile:
    drive = Drive(session, KEY, base_url=base)
    return await drive.load(1, f"https://drive.google.com/file/d/{drive_id}/view", drive_id)


async def test_google_formats_are_exported(base: str, session: aiohttp.ClientSession) -> None:
    inputs = Inputs(session, drive=Drive(session, KEY, base_url=base))
    text = (
        f"https://docs.google.com/document/d/{DOC}/edit "
        f"https://docs.google.com/spreadsheets/d/{SHEET}/edit "
        f"https://drive.google.com/file/d/{TXT}/view"
    )
    with capture_logs() as logs:
        inbound = await inputs.prepare("s1", _inbound(text))
    doc, sheet, csv = (inputs.get("s1", i) for i in range(1, 4))
    assert doc is not None and doc.name == "會議紀錄" and doc.text == "議程"
    assert sheet is not None and sheet.media_type == CSV and sheet.note == FIRST_SHEET
    assert csv is not None and csv.media_type == CSV and csv.label == ""
    assert "[附件 1] 會議紀錄（Google 文件，2 字" in inbound.text
    assert "[附件 2] 預算表（Google 試算表，8 字" in inbound.text
    # 金鑰不進日誌、不進附件
    assert KEY not in repr(logs) and KEY not in repr([doc, sheet, csv])


@pytest.mark.parametrize(
    ("drive_id", "kind", "note"),
    [
        (PDF, "unsupported", PDF_BROKEN),  # 檔頭是 PDF、內容壞掉
        (PRIVATE, "unsupported", NOT_SHARED),
        (FORM, "unsupported", UNSUPPORTED),
        (BIG, "unsupported", TOO_BIG),
        (BROKEN, "unsupported", FAILED),  # 匯出失敗
        (FOLDER_ID, "unsupported", FOLDER),
    ],
)
async def test_other_files(
    base: str, session: aiohttp.ClientSession, drive_id: str, kind: str, note: str
) -> None:
    with capture_logs() as logs:
        file = await _load(base, session, drive_id)
    assert file.kind == kind and file.note == note
    assert KEY not in json.dumps(logs, default=str)


async def test_without_key_drive_links_are_plain_links(
    session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    async def fake_link(_: object, index: int, url: str) -> InputFile:
        seen.append(url)
        return InputFile(index, url, "text", 1, text="x", label="網頁")

    monkeypatch.setattr("shield_ai.inputs.attachments.load_link", fake_link)
    url = f"https://docs.google.com/document/d/{DOC}/edit"
    await Inputs(session).prepare("s1", _inbound(url))  # 沒有設定 GOOGLE_API_KEY
    assert seen == [url]


@pytest.mark.parametrize("url", ["http://localhost:port/x", "http://a.tw:99999/"])
async def test_invalid_port_does_not_break_the_turn(
    base: str, session: aiohttp.ClientSession, url: str
) -> None:
    inputs = Inputs(session, drive=Drive(session, KEY, base_url=base))
    await inputs.prepare("s1", _inbound(f"看 {url}"))
    file = inputs.get("s1", 1)
    assert file is not None and file.kind == "unsupported" and file.note == FETCH_FAILED


@pytest.mark.parametrize(
    ("step", "reason", "note"),
    [
        ("meta", "rateLimitExceeded", FAILED),
        ("meta", "domainPolicy", NOT_SHARED),
        ("media", "userRateLimitExceeded", FAILED),
        ("media", "cannotDownloadFile", DENIED),
        ("export", "exportSizeLimitExceeded", DENIED),
        ("export", None, DENIED),  # 錯誤內容看不懂
    ],
)
async def test_403_is_not_always_unshared(
    session: aiohttp.ClientSession, step: str, reason: str | None, note: str
) -> None:
    """公開分享的檔案也會回 403：查太多次、關閉下載、太大不能匯出（#449）。"""
    mime = "application/vnd.google-apps.document" if step == "export" else "application/pdf"

    async def handle(request: web.Request) -> web.Response:
        kind = "export" if request.path.endswith("/export") else request.query.get("alt", "meta")
        if kind != step:
            return web.json_response({"name": "a", "mimeType": mime, "size": "5"})
        body = {"error": {"code": 403, "errors": [{"reason": reason}]}} if reason else {}
        return web.json_response(body, status=403)

    app = web.Application()
    app.router.add_get("/{tail:.*}", handle)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    try:
        file = await _load(f"http://127.0.0.1:{server.port}", session, PDF)
    finally:
        await server.close()
    assert (file.kind, file.note) == ("unsupported", note)
