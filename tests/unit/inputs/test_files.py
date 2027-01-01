"""附件內容辨識：看 magic bytes，不看副檔名（12 §2.2）。"""

import io
import zipfile
import zlib
from collections.abc import Callable
from typing import Any

import pytest
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    StreamObject,
    TextStringObject,
)

from shield_ai.inputs.files import (
    ARCHIVE,
    CSV,
    IMAGE_PENDING,
    IMAGE_TOO_BIG,
    MAX_IMAGE_BYTES,
    MAX_TEXT_CHARS,
    MEDIA,
    OFFICE,
    OTHER_DOCUMENT,
    PDF_BROKEN,
    PDF_ENCRYPTED,
    PDF_NO_TEXT,
    PDF_PAGE_BROKEN,
    PHOTO,
    TOO_MANY,
    TRUNCATED,
    UNKNOWN,
    InputFile,
    listing,
    to_input_file,
    unprocessed,
)
from shield_ai.safety.moderation.moderator import IMAGE_BLOCKED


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
    "text",
    [
        "こんにちは世界、日本語のファイルです。",
        "1\r\n00:01 --> 00:02\r\nありがとう！",
        "会議は①東京で行う",
    ],
)
def test_shift_jis_is_not_read_as_chinese(text: str) -> None:
    file = to_input_file(1, "字幕.srt", text.encode("cp932"))
    assert (file.kind, file.text) == ("text", text)


@pytest.mark.parametrize(
    "text",
    [
        "It’s the user’s report.",  # 用 GBK 也解得開，變成「It抯」
        "café résumé naïve",
        "Name;Größe\nMüller;12 €",
    ],
)
def test_windows_1252_is_read(text: str) -> None:
    assert to_input_file(1, "a.txt", text.encode("cp1252")).text == text


def test_a_chinese_word_in_english_is_not_western() -> None:
    text = "The meeting is at 台北 on Friday. See you there."
    assert to_input_file(1, "a.txt", text.encode("cp950")).text == text


@pytest.mark.parametrize(
    ("text", "encoding"),
    [
        ("简体中文说明文件，请阅读", "gbk"),
        ("姓名,分数\n张三,90\n李四,85", "gbk"),
        ("繁體中文說明文件，請閱讀", "cp950"),
        ("姓名,分數\n王小明,90", "cp950"),
        ("小華瀏覽碁石", "cp950"),
    ],
)
def test_big5_and_gbk_are_told_apart(text: str, encoding: str) -> None:
    assert to_input_file(1, "x.txt", text.encode(encoding)).text == text


def test_text_with_a_few_damaged_characters_is_still_read() -> None:
    """日誌照大小切檔時常切在中文字中間；一個字解不開，以前整份都變成「無法辨識的檔案格式」。"""
    text = "2026-12-23 10:00 使用者登入成功，系統開始處理訂單。\n" * 5
    file = to_input_file(1, "app.log", text.encode()[:-3])
    assert file.kind == "text"
    assert file.text == text[:-2] + "\ufffd"


def test_mostly_undecodable_data_is_not_text() -> None:
    data = "文字".encode() * 10 + b"\xff\xfe\xfd" * 10
    assert to_input_file(1, "x.bin", data).note == UNKNOWN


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
        (b"%PDF-1.7\n%\xe2\xe3", "unsupported", PDF_BROKEN),
        (_zip("[Content_Types].xml"), "unsupported", OFFICE),
        (_zip("a.txt"), "unsupported", ARCHIVE),
        (_zip("mimetype"), "unsupported", OTHER_DOCUMENT),  # .odt、.epub
        (_zip("Index/Document.iwa"), "unsupported", OTHER_DOCUMENT),  # Apple Pages
        (b"\x1f\x8b\x08\x00\x00", "unsupported", ARCHIVE),
        (b"MZ\x90\x00\x03\x00", "unsupported", ARCHIVE),
        (b"\x7fELF\x02\x01\x01\x00", "unsupported", ARCHIVE),
        (b"ID3\x04\x00\x00", "unsupported", MEDIA),
        (b"\x00\x00\x00\x18ftypmp42", "unsupported", MEDIA),
        (b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00", "unsupported", PHOTO),  # iPhone 照片
        (b"\x00\x00\x00\x1cftypavif\x00\x00\x00\x00", "unsupported", PHOTO),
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


def test_blocked_image_tells_the_model_not_to_ask_again() -> None:
    """#691：頁尾給使用者看的只有原因，提示只寫給模型。"""
    file = InputFile(1, "a.png", "unsupported", 1, note=IMAGE_BLOCKED)
    assert "重新上傳也一樣" in file.describe()
    assert unprocessed((file,)) == (f"附件 1 未處理：{IMAGE_BLOCKED}",)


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
        InputFile(3, "c.pdf", "unsupported", 1, note=PDF_NO_TEXT),
        InputFile(4, "d.zip", "unsupported", 1, note=ARCHIVE),
        InputFile(5, "e", "unsupported", 1, note=UNKNOWN),
        InputFile(6, "f", "unsupported", 1, note=TOO_MANY),
        InputFile(7, "g", "unsupported", 1, note=TOO_MANY),
    )
    assert unprocessed(files[:4]) == (f"附件 3 未處理：{PDF_NO_TEXT}", f"附件 4 未處理：{ARCHIVE}")
    assert unprocessed(files[5:]) == (f"附件 6、7 未處理：{TOO_MANY}",)
    assert unprocessed(files) == (
        f"附件 3 未處理：{PDF_NO_TEXT}",
        f"附件 4 未處理：{ARCHIVE}",
        "還有 2 種原因的附件未處理",
    )


def test_unprocessed_lists_truncated() -> None:
    files = (
        InputFile(1, "a.txt", "text", 1, text="x", note=TRUNCATED),
        InputFile(2, "b.csv", "text", 1, text="x", note="只讀得到第一個工作表"),
    )
    assert unprocessed(files) == (f"附件 1 只讀了一部分：{TRUNCATED}",)


def test_pdf_text_by_page(make_pdf: Callable[..., bytes]) -> None:
    file = to_input_file(1, "x.bin", make_pdf("Hello one", "", "Third page"))
    assert (file.kind, file.note) == ("pdf", "")
    assert file.text == "〔第 1 頁〕\nHello one\n\n〔第 2 頁〕\n\n\n〔第 3 頁〕\nThird page\n\n"
    assert [file.text[start:].split("\n", 1)[0] for start in file.pages] == [
        "〔第 1 頁〕",
        "〔第 2 頁〕",
        "〔第 3 頁〕",
    ]
    assert file.describe().startswith(f"[附件 1] x.bin（PDF，3 頁，{len(file.text)} 字，")


def test_pdf_owner_password_only_is_readable(make_pdf: Callable[..., bytes]) -> None:
    file = to_input_file(1, "a.pdf", make_pdf("Locked copy", owner="owner"))
    assert file.kind == "pdf" and "Locked copy" in file.text


@pytest.mark.parametrize(
    ("pages", "password", "note"),
    [
        (("Secret",), "pw", PDF_ENCRYPTED),
        (("", ""), "", PDF_NO_TEXT),  # 掃描檔：每頁都沒有文字
    ],
)
def test_pdf_unreadable(
    make_pdf: Callable[..., bytes], pages: tuple[str, ...], password: str, note: str
) -> None:
    file = to_input_file(1, "a.pdf", make_pdf(*pages, password=password))
    assert (file.kind, file.note, file.text) == ("unsupported", note, "")
    assert unprocessed((file,)) == (f"附件 1 未處理：{note}",)


@pytest.mark.parametrize("junk", [b"\n", b"\xef\xbb\xbf\r\n"])
def test_pdf_with_leading_bytes(make_pdf: Callable[..., bytes], junk: bytes) -> None:
    file = to_input_file(1, "a.pdf", junk + make_pdf("Hello one"))
    assert file.kind == "pdf" and "Hello one" in file.text


def test_text_about_pdf_is_not_a_pdf() -> None:
    assert to_input_file(1, "a.txt", "PDF 的開頭是 %PDF-1.7".encode()).kind == "text"


def _form_pdf(*fields: dict[str, Any], parent: dict[str, Any] | None = None) -> bytes:
    """一頁沒有文字、只有表單欄位的 PDF。"""
    writer = PdfWriter()
    page = writer.add_blank_page(300, 300)
    widgets = ArrayObject()
    above = None if parent is None else writer._add_object(_pdf_dict(parent))
    for values in fields:
        widget = _pdf_dict({"/Subtype": NameObject("/Widget"), **values})
        if above is not None:
            widget[NameObject("/Parent")] = above
        widgets.append(writer._add_object(widget))
    page[NameObject("/Annots")] = widgets
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _pdf_dict(values: dict[str, Any]) -> DictionaryObject:
    return DictionaryObject(
        {NameObject(k): TextStringObject(v) if type(v) is str else v for k, v in values.items()}
    )


def test_pdf_form_values_are_read() -> None:
    text_field, button = NameObject("/Tx"), NameObject("/Btn")
    data = _form_pdf(
        {"/FT": text_field, "/T": "name", "/TU": "姓名", "/V": "王小明"},
        {"/FT": text_field, "/T": "phone", "/V": ""},
        {"/FT": text_field, "/T": "pin", "/V": "1234", "/Ff": NumberObject(1 << 13)},
        {"/FT": button, "/T": "同意", "/V": NameObject("/Yes"), "/AS": NameObject("/Yes")},
        {"/FT": button, "/T": "訂閱", "/V": NameObject("/Off")},
        {"/FT": button, "/T": "送出"},
    )
    file = to_input_file(1, "a.pdf", data)
    assert file.kind == "pdf"
    assert file.text == "〔第 1 頁〕\n〔表單欄位〕\n姓名：王小明\n同意：☑\n訂閱：☐\n\n"


def test_pdf_form_field_inherits_from_its_parent() -> None:
    parent = {"/FT": NameObject("/Tx"), "/T": "地址", "/V": "臺北市"}
    file = to_input_file(1, "a.pdf", _form_pdf({}, {}, parent=parent))
    assert "地址：臺北市\n地址：臺北市" in file.text


def _with_links(pdf: bytes, *urls: str) -> bytes:
    writer = PdfWriter(clone_from=io.BytesIO(pdf))
    links = ArrayObject()
    for url in urls:
        action = _pdf_dict({"/S": NameObject("/URI"), "/URI": url})
        links.append(writer._add_object(_pdf_dict({"/Subtype": NameObject("/Link"), "/A": action})))
    writer.pages[0][NameObject("/Annots")] = links
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_pdf_links_not_written_on_the_page_are_listed(make_pdf: Callable[..., bytes]) -> None:
    data = _with_links(
        make_pdf("Sign up here or see www.a.tw/news"),
        "https://forms.gle/abc",
        "https://www.a.tw/news/",
        "https://forms.gle/abc",
        "mailto:a@example.com",
    )
    file = to_input_file(1, "a.pdf", data)
    assert file.text == (
        "〔第 1 頁〕\nSign up here or see www.a.tw/news\n"
        "〔這一頁的連結〕\nhttps://forms.gle/abc\n\n"
    )


def test_scanned_pdf_with_only_links_has_no_text(make_pdf: Callable[..., bytes]) -> None:
    file = to_input_file(1, "a.pdf", _with_links(make_pdf(""), "https://a.tw/"))
    assert (file.kind, file.note) == ("unsupported", PDF_NO_TEXT)


def test_broken_pdf_form_keeps_the_page_text(make_pdf: Callable[..., bytes]) -> None:
    writer = PdfWriter(clone_from=io.BytesIO(make_pdf("Hello")))
    writer.pages[0][NameObject("/Annots")] = ArrayObject([NumberObject(1)])
    buffer = io.BytesIO()
    writer.write(buffer)
    file = to_input_file(1, "a.pdf", buffer.getvalue())
    assert file.note == "" and "Hello" in file.text


def test_one_broken_pdf_page_keeps_the_others(make_pdf: Callable[..., bytes]) -> None:
    broken = make_pdf("Page one", "BROKEN", "Page three").replace(b"(BROKEN) Tj", b"(BROKEN  Tj")
    file = to_input_file(1, "a.pdf", broken)
    assert file.kind == "pdf" and len(file.pages) == 3
    assert "Page one" in file.text and "Page three" in file.text
    assert PDF_PAGE_BROKEN in file.text and "第 2 頁" in file.note
    only = make_pdf("BROKEN").replace(b"(BROKEN) Tj", b"(BROKEN  Tj")
    assert to_input_file(1, "a.pdf", only).note == PDF_BROKEN


def test_pdf_that_expands_hugely_is_refused(make_pdf: Callable[..., bytes]) -> None:
    """展開後太大的內容要拒絕；pypdf 7.4.2 之前的 ASCII85 沒有上限（#722）。"""
    content = StreamObject()
    content._data = zlib.compress(b"z" * 20_000_000 + b"~>")  # ASCII85 的 z 是 4 個位元組
    content[NameObject("/Filter")] = ArrayObject(
        [NameObject("/FlateDecode"), NameObject("/ASCII85Decode")]
    )
    writer = PdfWriter(clone_from=io.BytesIO(make_pdf("Hello")))
    writer.pages[0][NameObject("/Contents")] = writer._add_object(content)
    buffer = io.BytesIO()
    writer.write(buffer)
    assert len(buffer.getvalue()) < 30_000
    file = to_input_file(1, "a.pdf", buffer.getvalue())
    assert (file.kind, file.note) == ("unsupported", PDF_BROKEN)


def test_pdf_stops_at_text_limit(
    make_pdf: Callable[..., bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shield_ai.inputs.files.MAX_TEXT_CHARS", 30)
    file = to_input_file(1, "a.pdf", make_pdf("Page one text", "Page two text", "Page three"))
    assert len(file.text) == 30 and len(file.pages) == 2
    assert file.note.endswith("只讀取到第 2 頁（共 3 頁）")
