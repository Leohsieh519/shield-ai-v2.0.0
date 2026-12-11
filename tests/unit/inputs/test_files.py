"""附件內容辨識：看 magic bytes，不看副檔名（12 §2.2）。"""

import io
import zipfile

import pytest

from shield_ai.inputs.files import (
    ARCHIVE,
    CSV,
    IMAGE_PENDING,
    IMAGE_TOO_BIG,
    MAX_IMAGE_BYTES,
    MAX_TEXT_CHARS,
    MEDIA,
    OFFICE,
    PDF_PENDING,
    TOO_MANY,
    TRUNCATED,
    UNKNOWN,
    InputFile,
    listing,
    to_input_file,
    unprocessed,
)


def _zip(name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(name, "x")
    return buf.getvalue()


@pytest.mark.parametrize(
    "data",
    [
        "第一行\n第二行".encode(),
        "﻿BOM 開頭".encode(),
        "繁體中文 Big5".encode("cp950"),
        "UTF-16 文字".encode("utf-16"),
        b"a,b\n1,2\n",
    ],
)
def test_text_is_decoded(data: bytes) -> None:
    file = to_input_file(1, "x.bin", data)  # 副檔名不影響判斷
    assert file.kind == "text" and file.text and file.note == ""
    assert "﻿" not in file.text


@pytest.mark.parametrize(
    ("data", "media_type"),
    [
        (b"\x89PNG\r\n\x1a\n\x00\x00", "image/png"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "image/jpeg"),
        (b"GIF89a\x01\x00", "image/gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
    ],
)
def test_images_are_recognized(data: bytes, media_type: str) -> None:
    file = to_input_file(1, "a.txt", data)
    assert (file.kind, file.media_type, file.note) == ("image", media_type, IMAGE_PENDING)


def test_image_over_limit() -> None:
    data = b"\x89PNG\r\n\x1a\n" + b"\x00" * MAX_IMAGE_BYTES
    assert to_input_file(1, "a.png", data).note == IMAGE_TOO_BIG


@pytest.mark.parametrize(
    ("data", "kind", "note"),
    [
        (b"%PDF-1.7\n%\xe2\xe3", "pdf", PDF_PENDING),
        (_zip("[Content_Types].xml"), "unsupported", OFFICE),
        (_zip("a.txt"), "unsupported", ARCHIVE),
        (b"\x1f\x8b\x08\x00\x00", "unsupported", ARCHIVE),
        (b"MZ\x90\x00\x03\x00", "unsupported", ARCHIVE),
        (b"\x7fELF\x02\x01\x01\x00", "unsupported", ARCHIVE),
        (b"ID3\x04\x00\x00", "unsupported", MEDIA),
        (b"\x00\x00\x00\x18ftypmp42", "unsupported", MEDIA),
        (b"\x00\x01\x02\x03", "unsupported", UNKNOWN),
    ],
)
def test_other_types(data: bytes, kind: str, note: str) -> None:
    file = to_input_file(1, "看起來像文字.txt", data)
    assert (file.kind, file.note, file.text) == (kind, note, "")


def test_long_text_is_truncated() -> None:
    file = to_input_file(1, "a.txt", ("字" * (MAX_TEXT_CHARS + 10)).encode())
    assert len(file.text) == MAX_TEXT_CHARS and file.note == TRUNCATED


def test_listing() -> None:
    files = (
        InputFile(1, "報告\n.txt", "text", 2048, text="一二三"),
        InputFile(2, "a.zip", "unsupported", 10, note=ARCHIVE),
        InputFile(3, "b.png", "image", 3 * 1024 * 1024, note=IMAGE_PENDING),
    )
    assert listing(files).splitlines() == [
        "使用者這次附上的檔案（內容用 read_attachment 讀取）：",
        "[附件 1] 報告 .txt（文字，3 字，2 KB）",
        f"[附件 2] a.zip（未處理；{ARCHIVE}）",
        f"[附件 3] b.png（圖片，3.0 MB；{IMAGE_PENDING}）",
    ]


def test_csv_by_name_and_label() -> None:
    csv = to_input_file(1, "預算.CSV", b"a,b\n1,2\n")
    assert csv.media_type == CSV and "（CSV，8 字" in csv.describe()
    assert to_input_file(1, "a.txt", b"a,b\n").media_type == ""
    page = InputFile(2, "https://example.com", "text", 10, text="x", label="網頁")
    assert page.describe().startswith("[附件 2] https://example.com（網頁，1 字")


def test_unprocessed_groups_reasons() -> None:
    files = (
        InputFile(1, "a.txt", "text", 1, text="x"),
        InputFile(2, "b.png", "image", 1, note=IMAGE_PENDING),  # 圖片 image_edit 用得到
        InputFile(3, "c.pdf", "pdf", 1, note=PDF_PENDING),
        InputFile(4, "d.zip", "unsupported", 1, note=ARCHIVE),
        InputFile(5, "e", "unsupported", 1, note=UNKNOWN),
        InputFile(6, "f", "unsupported", 1, note=TOO_MANY),
        InputFile(7, "g", "unsupported", 1, note=TOO_MANY),
    )
    assert unprocessed(files[:4]) == (f"附件 3 未處理：{PDF_PENDING}", f"附件 4 未處理：{ARCHIVE}")
    assert unprocessed(files[5:]) == (f"附件 6、7 未處理：{TOO_MANY}",)
    assert unprocessed(files) == (
        f"附件 3 未處理：{PDF_PENDING}",
        f"附件 4 未處理：{ARCHIVE}",
        "還有 2 種原因的附件未處理",
    )
