"""Word / Excel / PowerPoint 附件抽字（12 §4）。

範例檔用 python-docx、openpyxl（開發相依）產生，pptx 是 python-pptx 產生後放在 `samples/`，
確認標準函式庫的解析器讀得懂真正的套件寫出來的檔案。
"""

import io
import time
import tracemalloc
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.styles import Font
from openpyxl.utils.datetime import CALENDAR_MAC_1904

from shield_ai.inputs.files import (
    ARCHIVE,
    OFFICE,
    OFFICE_BROKEN,
    OFFICE_LEGACY,
    OFFICE_TOO_BIG,
    TRUNCATED,
    to_input_file,
    unprocessed,
)


def _docx() -> bytes:
    doc = Document()
    doc.add_heading("年度報告", level=0)
    doc.add_heading("一、營收", level=1)
    doc.add_paragraph("今年營收成長 12%。")
    table = doc.add_table(rows=2, cols=2)
    for row, values in zip(table.rows, (("季度", "營收"), ("Q1", "100")), strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = value
    doc.add_heading("二、展望", level=2)
    doc.add_paragraph("明年持續\n擴張。")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _xlsx(rows: int = 2) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "銷售"
    sheet.append(["品名", "數量", None])
    sheet.append([])  # 空白列略過，但列號要對得上
    for n in range(rows):
        sheet.append(["蘋果", 3 + n])
    sheet["C3"] = "=B3*2"
    workbook.create_sheet("備註").append(["只有一格"])
    buf = io.BytesIO()
    workbook.save(buf)
    return buf.getvalue()


def _pptx() -> bytes:
    """python-pptx 1.0.2 產生的兩張投影片：第 1 張是「標題與內容」版面（標題「產品介紹」、
    內文兩行、備忘稿「記得講價格」），第 2 張是空白版面上的群組文字方塊「群組裡」與
    1×2 表格「甲 | 乙」。python-pptx 會帶進 Pillow，`pypdf` 偵測到 Pillow 就會載入它，
    CI 的記憶體門檻量到的就不是主機的實際狀況，所以範例檔直接放在 repo，不當開發相依。"""
    return (Path(__file__).parent / "samples" / "deck.pptx").read_bytes()


def test_docx_keeps_headings_and_tables() -> None:
    file = to_input_file(1, "報告.bin", _docx())  # 副檔名不影響判斷
    assert (file.kind, file.label, file.note, file.pages) == ("text", "Word 文件", "", ())
    assert file.text == (
        "# 年度報告\n\n## 一、營收\n\n今年營收成長 12%。\n\n季度 | 營收\nQ1 | 100\n\n"
        "### 二、展望\n\n明年持續\n擴張。\n\n"
    )
    assert file.describe().startswith("[附件 1] 報告.bin（Word 文件，")


def test_xlsx_lists_sheets_with_row_numbers() -> None:
    file = to_input_file(2, "a.xlsx", _xlsx())
    assert (file.kind, file.label, file.note) == ("text", "Excel 試算表", "")
    first, second = file.text[: file.pages[1]], file.text[file.pages[1] :]
    # 公式沒有快取的計算結果（不是 Excel 存的檔）時讀到空白，不會讀到公式本身
    assert first == "〔工作表 1：銷售〕\n列 1：品名 | 數量\n列 3：蘋果 | 3\n列 4：蘋果 | 4\n\n"
    assert second == "〔工作表 2：備註〕\n列 1：只有一格\n\n"
    assert file.pages == (0, len(first))


def test_pptx_reads_titles_body_tables_and_notes() -> None:
    file = to_input_file(3, "deck.pptx", _pptx())
    assert (file.kind, file.label, file.note) == ("text", "PowerPoint 簡報", "")
    first, second = file.text[: file.pages[1]], file.text[file.pages[1] :]
    assert first == "〔投影片 1〕\n標題：產品介紹\n第一點\n第二點\n備忘稿：記得講價格\n\n"
    assert second == "〔投影片 2〕\n群組裡\n甲 | 乙\n\n"


def test_xlsx_stops_at_text_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shield_ai.inputs.files.MAX_TEXT_CHARS", 40)
    file = to_input_file(1, "a.xlsx", _xlsx(rows=50))
    assert len(file.text) == 40 and len(file.pages) == 1
    assert file.note.endswith("只讀取到第 1 個工作表（共 2 個）")
    assert unprocessed((file,)) == (f"附件 1 只讀了一部分：{file.note}",)


def test_docx_stops_at_text_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shield_ai.inputs.files.MAX_TEXT_CHARS", 10)
    file = to_input_file(1, "a.docx", _docx())
    assert (len(file.text), file.note) == (10, TRUNCATED)


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("data", "note"),
    [
        (_zip({"[Content_Types].xml": b"x", "visio/document.xml": b"x"}), OFFICE),
        (_zip({"[Content_Types].xml": b"x", "word/document.xml": b"<broken"}), OFFICE_BROKEN),
        (_docx()[:-200], ARCHIVE),  # zip 目錄被截掉：當成一般壓縮檔，不解壓
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1\x00\x00", OFFICE_LEGACY),
    ],
)
def test_unreadable_office_files(data: bytes, note: str) -> None:
    file = to_input_file(1, "a.docx", data)
    assert (file.kind, file.note, file.text) == ("unsupported", note, "")


def test_zip_bomb_is_not_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shield_ai.inputs.files.MAX_UNZIPPED", 1024)
    bomb = _zip(
        {"[Content_Types].xml": b"x", "word/document.xml": b"x", "word/media/a.png": b" " * 2048}
    )
    assert to_input_file(1, "a.docx", bomb).note == OFFICE_TOO_BIG


def test_large_xml_is_not_loaded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shield_ai.inputs.files.MAX_XML", 1024)
    styles = {"[Content_Types].xml": b"x", "word/document.xml": b"x"}
    big = _zip({**styles, "word/styles.xml": b" " * 2048})
    assert to_input_file(1, "a.docx", big).note == OFFICE_TOO_BIG


@pytest.mark.parametrize(
    ("make", "streamed"), [(_docx, "word/document.xml"), (_xlsx, "xl/worksheets/sheet1.xml")]
)
def test_streamed_parts_have_no_xml_limit(
    make: Callable[[], bytes], streamed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Word 本文與 Excel 工作表逐段串流，不受整份載入的上限限制。"""
    data = make()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        sizes = {e.filename: e.file_size for e in archive.infolist() if e.filename != streamed}
    monkeypatch.setattr("shield_ai.inputs.files.MAX_XML", max(sizes.values()))
    assert to_input_file(1, "a", data).kind == "text"
    monkeypatch.setattr("shield_ai.inputs.files.MAX_XML", max(sizes.values()) - 1)
    assert to_input_file(1, "a", data).note == OFFICE_TOO_BIG


def _strict(data: bytes) -> bytes:
    """改成「Strict Open XML」存檔的命名空間。"""
    names = [
        (f"{family}/2006/{rest}", f"{family}/{rest}")
        for family, rest in (
            ("wordprocessingml", "main"),
            ("spreadsheetml", "main"),
            ("presentationml", "main"),
            ("drawingml", "main"),
            ("officeDocument", "relationships"),
            ("officeDocument", "math"),
        )
    ]
    files = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for part in archive.namelist():
            content = archive.read(part)
            for usual, strict in names:
                content = content.replace(
                    f"http://schemas.openxmlformats.org/{usual}".encode(),
                    f"http://purl.oclc.org/ooxml/{strict}".encode(),
                )
            files[part] = content
    return _zip(files)


@pytest.mark.parametrize("make", [_docx, _xlsx, _pptx])
def test_strict_open_xml_reads_the_same(make: Callable[[], bytes]) -> None:
    usual = to_input_file(1, "檔案", make())
    strict = to_input_file(1, "檔案", _strict(make()))
    assert usual.text
    assert (strict.text, strict.pages, strict.note) == (usual.text, usual.pages, usual.note)


def test_xlsx_dates_and_booleans() -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append([datetime(2026, 12, 19), datetime(2026, 12, 19, 8, 30), True, 1.5, 46000])
    buf = io.BytesIO()
    workbook.save(buf)
    file = to_input_file(1, "a.xlsx", buf.getvalue())
    assert "列 1：2026-12-19 | 2026-12-19 08:30:00 | TRUE | 1.5 | 46000\n" in file.text


_W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_S_NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_R_NS = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
_RELS_NS = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'


def _sheet_zip(cell: str) -> bytes:
    return _zip(
        {
            "[Content_Types].xml": b"x",
            "xl/workbook.xml": f"<workbook {_S_NS} {_R_NS}><sheets>"
            '<sheet name="a" sheetId="1" r:id="rId1"/></sheets></workbook>'.encode(),
            "xl/_rels/workbook.xml.rels": f'<Relationships {_RELS_NS}><Relationship Id="rId1" '
            'Type="http://x/worksheet" Target="worksheets/sheet1.xml"/></Relationships>'.encode(),
            "xl/worksheets/sheet1.xml": f'<worksheet {_S_NS}><sheetData><row r="1">'
            f'<c r="{cell}" t="inlineStr"><is><t>x</t></is></c>'
            "</row></sheetData></worksheet>".encode(),
        }
    )


@pytest.mark.parametrize(
    ("value", "number_format", "expected"),
    [
        (0.75, "h:mm", "18:00:00"),
        (0.75, "[$-404]AM/PM h:mm;@", "18:00:00"),
        (0, "h:mm", "00:00:00"),
        (1.0625, "[h]:mm:ss", "25:30:00"),
        (1.0625, "[h]:mm", "25:30:00"),
        (-0.5, "[h]:mm", "-12:00:00"),
        (46000, 'm"月"', "2025-12-09"),
        (46000.5, "[Red]yyyy/m/d", "2025-12-09 12:00:00"),
        # Excel 顯示成 #### 的：照原始數字，不影響其他儲存格
        (912345678, "yyyy/m/d", "912345678"),
        (-5, "yyyy/m/d", "-5"),
        # 不是日期的格式
        (1234.5, '#,##0.00 "days"', "1234.5"),
        (1234.5, "[Red]0.00E+00", "1234.5"),
        (1234.5, "General", "1234.5"),
    ],
)
def test_xlsx_dates_times_and_durations(value: float, number_format: str, expected: str) -> None:
    book = Workbook()
    book.active["A1"] = value
    book.active["A1"].number_format = number_format
    buf = io.BytesIO()
    book.save(buf)
    assert to_input_file(1, "a.xlsx", buf.getvalue()).text.endswith(f"列 1：{expected}\n\n")


@pytest.mark.parametrize("number_format", ["yyyy-mm-dd", "[h]:mm", "General"])
def test_xlsx_formula_without_cached_value(number_format: str) -> None:
    """openpyxl 不計算公式，存成空的 `<v/>`；日期格式的格子以前會讓整份檔案變成「損毀」。"""
    book = Workbook()
    sheet = book.active
    sheet.append(["到期日", "=TODAY()", "備註"])
    sheet["B1"].number_format = number_format
    data = io.BytesIO()
    book.save(data)
    assert to_input_file(1, "a.xlsx", data.getvalue()).text.endswith("列 1：到期日 |  | 備註\n\n")


def test_xlsx_1904_dates() -> None:
    book = Workbook()
    book.epoch = CALENDAR_MAC_1904
    book.active.append([datetime(2026, 1, 1), datetime(2026, 1, 1, 8, 30)])
    buf = io.BytesIO()
    book.save(buf)
    text = to_input_file(1, "a.xlsx", buf.getvalue()).text
    assert "列 1：2026-01-01 | 2026-01-01 08:30:00" in text


@pytest.mark.parametrize(
    ("value", "number_format", "expected"),
    [
        (912345678, "0000000000", "0912345678"),
        (912345678, "0000-000-000", "0912-345-678"),
        (223456789, r"\(00\)\ 0000\-0000;@", "(02) 2345-6789"),
        (123, '"0"0000', "00123"),
        (1234567, "00000", "1234567"),
        (1234567, "00-000", "1234-567"),
        (7, "0", "7"),
        (-7, "000", "-7"),
        (1.5, "000", "1.5"),
    ],
)
def test_xlsx_keeps_leading_zeros(value: float, number_format: str, expected: str) -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet["A1"] = value
    sheet["A1"].number_format = number_format
    buf = io.BytesIO()
    workbook.save(buf)
    assert to_input_file(1, "名單.xlsx", buf.getvalue()).text.splitlines()[1] == f"列 1：{expected}"


def test_xlsx_struck_cells_are_marked() -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(["停售品", 1200, "正常", None])
    for cell in (sheet["A1"], sheet["B1"], sheet["D1"]):
        cell.font = Font(strike=True)
    old = TextBlock(InlineFont(strike=True), "1,000")
    sheet["A2"] = CellRichText("特價 ", old, " 800")
    buf = io.BytesIO()
    workbook.save(buf)
    lines = to_input_file(1, "價目表.xlsx", buf.getvalue()).text.splitlines()
    assert lines[1:3] == ["列 1：~~停售品~~ | ~~1200~~ | 正常", "列 2：特價 ~~1,000~~ 800"]


def test_xlsx_text_merged_down_is_repeated() -> None:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    for row in [
        ("部門", "姓名", "獎金", "備註"),
        ("業務部", "甲", 9000, "很長" * 60),
        (None, "乙"),
        (),
        (None, "丙"),
        ("財務部", "丁", 100, "無"),
        (datetime(2026, 12, 25), "戊"),
        (None, "己"),
    ]:
        sheet.append(row)
    for merged in ("A2:A5", "C2:C5", "D2:D5", "A6:B6", "A7:A8"):
        sheet.merge_cells(merged)
    buffer = io.BytesIO()
    book.save(buffer)
    lines = to_input_file(1, "a.xlsx", buffer.getvalue()).text.strip().split("\n")
    assert lines[1:] == [
        "列 1：部門 | 姓名 | 獎金 | 備註",
        f"列 2：業務部 | 甲 | 9000 | {'很長' * 60}",
        "列 3：業務部 | 乙",
        "列 5：業務部 | 丙",
        "列 6：財務部 |  | 100 | 無",
        "列 7：2026-12-25 | 戊",
        "列 8：2026-12-25 | 己",
    ]


def test_xlsx_column_beyond_excel_limit_is_broken() -> None:
    """照欄號補空格：`ZZZZZ1` 不擋的話 zip 不到 1 KB 就能吃掉幾百 MB。"""
    assert to_input_file(1, "a.xlsx", _sheet_zip("XFD1")).text.endswith(
        "列 1：" + " | " * 16383 + "x\n\n"
    )
    assert to_input_file(1, "a.xlsx", _sheet_zip("XFE1")).note == OFFICE_BROKEN
    assert to_input_file(1, "a.xlsx", _sheet_zip("ZZZZZ1")).note == OFFICE_BROKEN


@pytest.mark.parametrize("filler", ["<w:p/>", "<w:bookmarkStart/>"])
def test_docx_streaming_drops_read_elements(filler: str) -> None:
    """只 clear() 不夠，清空的段落還掛在本文上；段落以外的兄弟元素也要讀完就丟。"""
    body = filler * 200_000
    document = f"<w:document {_W_NS}><w:body>{body}<w:p><w:r><w:t>尾</w:t></w:r></w:p>"
    xml = document.encode() + b"</w:body></w:document>"
    data = _zip({"[Content_Types].xml": b"x", "word/document.xml": xml})
    tracemalloc.start()
    try:
        file = to_input_file(1, "a.docx", data)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert file.text == "尾\n\n"
    assert peak < 4 * 1024 * 1024  # 沒有拿掉的話約 14 MB


def test_large_rels_counts_toward_xml_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("shield_ai.inputs.files.MAX_XML", 1024)
    parts = {"[Content_Types].xml": b"x", "word/document.xml": b"x"}
    big = _zip({**parts, "word/_rels/document.xml.rels": b" " * 2048})
    assert to_input_file(1, "a.docx", big).note == OFFICE_TOO_BIG


@pytest.mark.parametrize("depth", [900, 50_000])
def test_deeply_nested_xml_is_fast(depth: int) -> None:
    """每層都掃一次祖先鏈的話，5 萬層要好幾十秒，會卡住 bot（主機只有半顆 CPU）。"""
    nested = "<a>" * depth + "</a>" * depth
    document = f"<w:document {_W_NS}><w:body>{nested}<w:p><w:r><w:t>尾</w:t></w:r></w:p>"
    xml = document.encode() + b"</w:body></w:document>"
    data = _zip({"[Content_Types].xml": b"x", "word/document.xml": xml})
    started = time.perf_counter()
    file = to_input_file(1, "a.docx", data)
    assert time.perf_counter() - started < 1
    assert (file.text, file.note) == (("尾\n\n", "") if depth < 1000 else ("", OFFICE_BROKEN))


_MC_NS = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'


def _docx_body(body: str) -> str:
    xml = f"<w:document {_W_NS} {_MC_NS}><w:body>{body}</w:body></w:document>"
    data = _zip({"[Content_Types].xml": b"x", "word/document.xml": xml.encode()})
    return to_input_file(1, "a.docx", data).text


def _p(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


def test_docx_text_box_is_read_once() -> None:
    """Word 把文字方塊存兩份：`Choice` 給新版、`Fallback` 給舊版。"""
    box = f"<w:txbxContent>{_p('方塊一')}{_p('方塊二')}</w:txbxContent>"
    copies = f"<mc:Choice>{box}</mc:Choice><mc:Fallback>{box}</mc:Fallback>"
    text = _docx_body(
        f"<w:p><w:r><w:t>前</w:t><mc:AlternateContent>{copies}</mc:AlternateContent></w:r>"
        "<w:r><w:t>後</w:t></w:r></w:p>"
    )
    assert text == "前後\n方塊一\n方塊二\n\n"


def test_docx_nested_table_is_read_once() -> None:
    inner = f"<w:tbl><w:tr><w:tc>{_p('內一')}</w:tc><w:tc>{_p('內二')}</w:tc></w:tr></w:tbl>"
    text = _docx_body(
        f"<w:tbl><w:tr><w:tc>{_p('外')}{inner}</w:tc><w:tc>{_p('右')}</w:tc></w:tr></w:tbl>"
    )
    assert text == "外 內一 內二 | 右\n\n"


def test_docx_moved_text_is_read_at_its_new_place() -> None:
    moved = "<w:r><w:t>搬移</w:t></w:r>"
    text = _docx_body(
        f"<w:p><w:moveFrom>{moved}</w:moveFrom></w:p>{_p('中間')}"
        f"<w:p><w:moveTo>{moved}</w:moveTo></w:p>"
    )
    assert text == "中間\n\n搬移\n\n"


@pytest.mark.parametrize(
    ("style", "formats", "expected"),
    [
        (31, "", "2025-12-09"),  # 中文版 Excel 的 yyyy"年"m"月"d"日"：檔案裡沒有格式代碼
        (57, "", "2025-12-09"),  # 民國年
        (57, '<numFmt numFmtId="57" formatCode="0.00"/>', "46000"),  # 檔案自己定義的優先
    ],
)
def test_xlsx_builtin_chinese_dates(style: int, formats: str, expected: str) -> None:
    styles = (
        f"<styleSheet {_S_NS}><numFmts>{formats}</numFmts>"
        f'<cellXfs><xf numFmtId="0"/><xf numFmtId="{style}"/></cellXfs></styleSheet>'
    )
    data = _zip(
        {
            "[Content_Types].xml": b"x",
            "xl/workbook.xml": f"<workbook {_S_NS} {_R_NS}><sheets>"
            '<sheet name="a" sheetId="1" r:id="rId1"/></sheets></workbook>'.encode(),
            "xl/_rels/workbook.xml.rels": f'<Relationships {_RELS_NS}><Relationship Id="rId1" '
            'Type="http://x/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" '
            'Type="http://x/styles" Target="styles.xml"/></Relationships>'.encode(),
            "xl/styles.xml": styles.encode(),
            "xl/worksheets/sheet1.xml": f'<worksheet {_S_NS}><sheetData><row r="1">'
            '<c r="A1" s="1"><v>46000</v></c></row></sheetData></worksheet>'.encode(),
        }
    )
    assert to_input_file(1, "a.xlsx", data).text.endswith(f"列 1：{expected}\n\n")


def test_docx_superscript_numbers_do_not_join_the_base() -> None:
    def run(text: str, align: str = "") -> str:
        style = f'<w:rPr><w:vertAlign w:val="{align}"/></w:rPr>' if align else ""
        return f"<w:r>{style}<w:t>{text}</w:t></w:r>"

    body = run("10") + run("3", "superscript") + run(" H") + run("2", "subscript") + run("O")
    assert _docx_body(f"<w:p>{body}</w:p>").strip() == "10³ H2O"


def test_docx_struck_text_is_marked() -> None:
    def run(text: str, style: str = "") -> str:
        return f"<w:r><w:rPr>{style}</w:rPr><w:t>{text}</w:t></w:r>"

    body = (
        run("原價 ")
        + run("1,0", "<w:strike/>")
        + run("00", "<w:dstrike w:val='true'/>")
        + run(" ", "<w:strike/>")
        + run(" 特價 800", "<w:strike w:val='0'/>")
    )
    assert _docx_body(f"<w:p>{body}</w:p>").strip() == "原價 ~~1,000~~  特價 800"


_M_NS = 'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"'


def _m(text: str) -> str:
    return f"<m:r><m:t>{text}</m:t></m:r>"


_SQUARE = f"<m:sSup><m:e>{_m('b')}</m:e><m:sup>{_m('2')}</m:sup></m:sSup>"


@pytest.mark.parametrize(
    ("math", "expected"),
    [
        (
            f"{_m('x=')}<m:f><m:num>{_m('-b±')}<m:rad><m:radPr><m:degHide/></m:radPr><m:deg/>"
            f"<m:e>{_SQUARE}{_m('-4ac')}</m:e></m:rad></m:num><m:den>{_m('2a')}</m:den></m:f>",
            "x=(-b±√(b^2-4ac))/(2a)",
        ),
        (
            f"<m:sSup><m:e><m:d><m:e>{_m('a+b')}</m:e></m:d></m:e><m:sup>{_m('10')}</m:sup></m:sSup>",
            "(a+b)^10",
        ),
        (
            '<m:nary><m:naryPr><m:chr m:val="∑"/></m:naryPr>'
            f"<m:sub>{_m('i=1')}</m:sub><m:sup>{_m('n')}</m:sup><m:e>{_m('i')}</m:e></m:nary>",
            "∑_(i=1)^n i",
        ),
        (
            '<m:d><m:dPr><m:begChr m:val="{"/><m:endChr m:val=""/></m:dPr><m:e><m:eqArr>'
            f"<m:e>{_m('x+y=3')}</m:e><m:e>{_m('x-y=1')}</m:e></m:eqArr></m:e></m:d>",
            "{x+y=3; x-y=1",
        ),
        (
            f"<m:m><m:mr><m:e>{_m('1')}</m:e><m:e>{_m('2')}</m:e></m:mr>"
            f"<m:mr><m:e>{_m('3')}</m:e><m:e>{_m('4')}</m:e></m:mr></m:m>",
            "1, 2; 3, 4",
        ),
        (f"<m:acc><m:e>{_m('v')}</m:e></m:acc>", "v"),  # 不認得的結構至少留下內容
    ],
)
def test_docx_equations(math: str, expected: str) -> None:
    text = _docx_body(
        f"<w:p><w:r><w:t>求 </w:t></w:r><m:oMath {_M_NS}>{math}</m:oMath>"
        "<w:r><w:t> 的值</w:t></w:r></w:p>"
    )
    assert text.strip() == f"求 {expected} 的值"


def test_docx_non_breaking_hyphen() -> None:
    text = _docx_body("<w:p><w:r><w:t>02</w:t><w:noBreakHyphen/><w:t>2345</w:t></w:r></w:p>")
    assert text.strip() == "02-2345"


def _slide(shapes: str, parts: dict[str, bytes] | None = None) -> str:
    a = "http://schemas.openxmlformats.org/drawingml/2006/main"
    p = "http://schemas.openxmlformats.org/presentationml/2006/main"
    a14 = "http://schemas.microsoft.com/office/drawing/2010/main"
    slide = (
        f'<p:sld xmlns:a="{a}" xmlns:p="{p}" xmlns:a14="{a14}" {_MC_NS}><p:cSld><p:spTree>'
        f"{shapes}</p:spTree></p:cSld></p:sld>"
    )
    data = _zip(
        {
            "[Content_Types].xml": b"x",
            "ppt/presentation.xml": f'<p:presentation xmlns:p="{p}" {_R_NS}><p:sldIdLst>'
            '<p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>'.encode(),
            "ppt/_rels/presentation.xml.rels": f'<Relationships {_RELS_NS}><Relationship Id="rId1" '
            'Type="http://x/slide" Target="slides/slide1.xml"/></Relationships>'.encode(),
            "ppt/slides/slide1.xml": slide.encode(),
            **(parts or {}),
        }
    )
    return to_input_file(1, "a.pptx", data).text


def _shape(body: str) -> str:
    return f"<p:sp><p:txBody><a:p>{body}</a:p></p:txBody></p:sp>"


def test_pptx_text_box_with_an_equation() -> None:
    """有公式的文字方塊，PowerPoint 整個包在 `mc:AlternateContent` 裡。"""
    math = f"<a14:m><m:oMath {_M_NS}>{_m('a=')}{_SQUARE}</m:oMath></a14:m>"
    shapes = (
        '<mc:AlternateContent><mc:Choice Requires="a14">'
        f"{_shape(f'<a:r><a:t>面積 </a:t></a:r>{math}')}</mc:Choice>"
        f"<mc:Fallback>{_shape('<a:r><a:t>備用</a:t></a:r>')}</mc:Fallback></mc:AlternateContent>"
    )
    assert _slide(shapes) == "〔投影片 1〕\n面積 a=b^2\n\n"


def test_pptx_superscript_and_struck_text() -> None:
    def run(text: str, style: str = "") -> str:
        return f"<a:r><a:rPr {style}/><a:t>{text}</a:t></a:r>"

    body = (
        run("10")
        + run("3", 'baseline="30000"')
        + run(" H")
        + run("2", 'baseline="-25000"')
        + run("O 原價 ")
        + run("1,0", 'strike="sngStrike"')
        + run("00", 'strike="dblStrike"')
        + run(" 特價 800", 'strike="noStrike"')
    )
    assert _slide(_shape(body)) == "〔投影片 1〕\n10³ H2O 原價 ~~1,000~~ 特價 800\n\n"


def test_xlsx_superscript_phonetic_and_long_decimals() -> None:
    raised = '<r><rPr><vertAlign val="superscript"/></rPr><t>3</t></r>'
    strings = (
        f"<si><r><t>10</t></r>{raised}<r><t> 元</t></r></si>"
        '<si><t>東京</t><rPh sb="0" eb="2"><t>トウキョウ</t></rPh></si>'
    )
    cells = (
        '<c t="s"><v>0</v></c><c t="s"><v>1</v></c>'
        f'<c t="inlineStr"><is><r><t>5</t></r>{raised}</is></c>'
        "<c><v>0.30000000000000004</v></c><c><v>1234.5</v></c><c><v>1234567890123456</v></c>"
    )
    rels = "".join(
        f'<Relationship Id="rId{n}" Type="http://x/{kind}" Target="{kind}.xml"/>'
        for n, kind in enumerate(("worksheet", "sharedStrings"), 1)
    )
    rels = f"<Relationships {_RELS_NS}>{rels}</Relationships>"
    data = _zip(
        {
            "[Content_Types].xml": b"x",
            "xl/workbook.xml": f"<workbook {_S_NS} {_R_NS}><sheets>"
            '<sheet name="a" sheetId="1" r:id="rId1"/></sheets></workbook>'.encode(),
            "xl/_rels/workbook.xml.rels": rels.encode(),
            "xl/sharedStrings.xml": f"<sst {_S_NS}>{strings}</sst>".encode(),
            "xl/worksheet.xml": f'<worksheet {_S_NS}><sheetData><row r="1">{cells}</row>'
            "</sheetData></worksheet>".encode(),
        }
    )
    assert "列 1：10³ 元 | 東京 | 5³ | 0.3 | 1234.5 | 1234567890123456" in (
        to_input_file(1, "a.xlsx", data).text
    )


def _run(inner: str) -> str:
    return f"<w:r>{inner}</w:r>"


def _form_box(state: str) -> str:
    box = f"<w:ffData><w:checkBox>{state}</w:checkBox></w:ffData>"
    return f'<w:fldChar w:fldCharType="begin">{box}</w:fldChar>'


@pytest.mark.parametrize(
    ("mark", "expected"),
    [
        ('<w:sym w:font="Wingdings" w:char="F0FE"/>', "☑"),
        ('<w:sym w:font="Wingdings" w:char="00A8"/>', "☐"),
        ('<w:sym w:font="Wingdings 2" w:char="F052"/>', "☑"),
        ('<w:sym w:font="Wingdings" w:char="F0E0"/>', ""),  # 箭頭等裝飾照舊不讀
        (_form_box('<w:default w:val="0"/><w:checked/>'), "☑"),
        (_form_box('<w:default w:val="1"/><w:checked w:val="0"/>'), "☐"),
        (_form_box('<w:default w:val="1"/>'), "☑"),
    ],
)
def test_docx_form_marks(mark: str, expected: str) -> None:
    text = _docx_body(f"<w:p>{_run(mark)}{_run('<w:t>同意</w:t>')}</w:p>")
    assert text == f"{expected}同意\n\n"


def test_docx_ruby_keeps_only_the_base_text() -> None:
    ruby = (
        f"<w:ruby><w:rt>{_run('<w:t>ㄏㄢˋ</w:t>')}</w:rt>"
        f"<w:rubyBase>{_run('<w:t>漢</w:t>')}</w:rubyBase></w:ruby>"
    )
    assert _docx_body(f"<w:p>{_run(ruby)}{_run('<w:t>字</w:t>')}</w:p>") == "漢字\n\n"


_LINK_RELS = (
    f"<Relationships {_RELS_NS}>"
    '<Relationship Id="rId8" Type="http://x/hyperlink" TargetMode="External" '
    'Target="https://forms.gle/abc"/></Relationships>'
).encode()


def test_docx_links_that_do_not_say_where_they_go() -> None:
    def link(text: str) -> str:
        return f'<w:hyperlink r:id="rId8">{text}</w:hyperlink>'

    here = link(_run("<w:t>這</w:t>") + _run("<w:t>裡</w:t>"))
    paragraphs = [
        f"<w:p>{_run('<w:t>報名請按</w:t>')}{here}{_run('<w:t>。</w:t>')}</w:p>",
        f"<w:p>{link(_run('<w:t>主辦單位</w:t>'))}</w:p>",
        f'<w:p><w:hyperlink w:anchor="a">{_run("<w:t>這裡</w:t>")}</w:hyperlink></w:p>',
    ]
    xml = f"<w:document {_W_NS} {_R_NS}><w:body>{''.join(paragraphs)}</w:body></w:document>"
    data = _zip(
        {
            "[Content_Types].xml": b"x",
            "word/document.xml": xml.encode(),
            "word/_rels/document.xml.rels": _LINK_RELS,
        }
    )
    assert to_input_file(1, "a.docx", data).text.split() == [
        "報名請按這裡（https://forms.gle/abc）。",
        "主辦單位",
        "這裡",
    ]


def test_pptx_links_that_do_not_say_where_they_go() -> None:
    def run(text: str, link: str = "") -> str:
        return f"<a:r><a:rPr>{link}</a:rPr><a:t>{text}</a:t></a:r>"

    click = f'<a:hlinkClick {_R_NS} r:id="rId8"/>'
    body = run("報名請按") + run("這", click) + run("裡", click) + run("。")
    text = _slide(_shape(body), {"ppt/slides/_rels/slide1.xml.rels": _LINK_RELS})
    assert "報名請按這裡（https://forms.gle/abc）。" in text


def test_docx_cells_merged_down_repeat_their_text() -> None:
    def cell(text: str, merge: str = "") -> str:
        return f"<w:tc><w:tcPr>{merge}</w:tcPr>{_p(text)}</w:tc>"

    start, more = '<w:vMerge w:val="restart"/>', "<w:vMerge/>"
    wide = '<w:gridSpan w:val="2"/>'
    rows = [
        cell("業務部", wide + start) + cell("甲"),
        cell("", wide + more) + cell("乙"),
        cell("說明" * 60, start) + cell("一") + cell("丙"),
        cell("", more) + cell("二") + cell(""),
    ]
    text = _docx_body(f"<w:tbl>{''.join(f'<w:tr>{r}</w:tr>' for r in rows)}</w:tbl>")
    lines = text.strip("\n").split("\n")
    assert lines == ["業務部 |  | 甲", "業務部 |  | 乙", f"{'說明' * 60} | 一 | 丙", " | 二 | "]


def test_pptx_cells_merged_down_repeat_their_text() -> None:
    def cell(text: str, merge: str = "") -> str:
        return f"<a:tc{merge}><a:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></a:txBody></a:tc>"

    rows = [
        cell("部門") + cell("姓名"),
        cell("業務部", ' rowSpan="2"') + cell("甲"),
        cell("", ' vMerge="1"') + cell("乙"),
    ]
    table = "".join(f"<a:tr>{row}</a:tr>" for row in rows)
    text = _slide(f"<p:graphicFrame><a:tbl>{table}</a:tbl></p:graphicFrame>")
    assert "部門 | 姓名\n業務部 | 甲\n業務部 | 乙\n" in text


def test_docx_merged_cells_keep_columns_aligned() -> None:
    def cell(text: str, span: str = "") -> str:
        return f"<w:tc><w:tcPr>{span}</w:tcPr>{_p(text)}</w:tc>"

    wide = '<w:gridSpan w:val="2"/>'
    rows = [
        cell("標題", '<w:gridSpan w:val="3"/>'),  # 後面沒有其他格就不補
        cell("成績", wide) + cell("備註"),
        cell("國文") + cell("數學") + cell("全勤"),
        '<w:trPr><w:gridBefore w:val="2"/></w:trPr>' + cell("無"),
        cell("壞檔", '<w:gridSpan w:val="999999999"/>') + cell("尾"),
    ]
    text = _docx_body(f"<w:tbl>{''.join(f'<w:tr>{r}</w:tr>' for r in rows)}</w:tbl>")
    lines = text.strip("\n").split("\n")
    assert lines[:4] == ["標題", "成績 |  | 備註", "國文 | 數學 | 全勤", " |  | 無"]
    assert lines[4].count("|") == 63
