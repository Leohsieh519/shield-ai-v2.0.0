"""Word / Excel / PowerPoint 抽字（docs/12-attachments-and-media.md §4）。

解析器全部延遲載入，和 `pypdf` 一樣只有收到這類檔案才占記憶體。抽出的文字是不可信的
外部內容，照舊由 `read_attachment` 包成 untrusted、經過輸入審查。
"""

import io
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    from pptx.shapes.base import BaseShape

Format = Literal["docx", "xlsx", "pptx"]

_MAIN_PARTS: dict[str, Format] = {
    "word/document.xml": "docx",
    "xl/workbook.xml": "xlsx",
    "ppt/presentation.xml": "pptx",
}
LABELS: dict[Format, str] = {"docx": "Word 文件", "xlsx": "Excel 試算表", "pptx": "PowerPoint 簡報"}
UNITS: dict[Format, tuple[str, str]] = {"xlsx": ("個", "工作表"), "pptx": ("張", "投影片")}
"""分段的單位（量詞、名稱）：投影片、工作表各一段，`read_attachment` 可以用 page 跳過去；
Word 不分段。"""


def format_of(names: Iterable[str]) -> Format | None:
    """依 zip 目錄裡的主要部分分辨格式；其他 Office Open XML（例如 .vsdx）回傳 None。"""
    return next((fmt for part, fmt in _MAIN_PARTS.items() if part in names), None)


@dataclass(frozen=True, slots=True)
class Extracted:
    chunks: list[str]
    """投影片、工作表一個一段；Word 是一個段落或表格一段。累積到 `limit` 字就停。"""
    total: int
    """投影片或工作表的總數（Word 是 0），截斷時告訴使用者讀到哪裡。"""


def extract(fmt: Format, data: bytes, limit: int) -> Extracted:
    """抽字；壞掉的檔案會丟出解析器的各種例外，由呼叫端處理。"""
    if fmt == "docx":
        return _docx(data, limit)
    if fmt == "xlsx":
        return _xlsx(data, limit)
    return _pptx(data, limit)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _row(cells: Iterable[str]) -> str:
    return " | ".join(_one_line(cell) for cell in cells)


def _docx(data: bytes, limit: int) -> Extracted:
    from docx import Document  # 延遲載入（12 §4）
    from docx.table import Table

    chunks: list[str] = []
    length = 0
    for block in Document(io.BytesIO(data)).iter_inner_content():
        if length >= limit:
            break
        text = _docx_table(block) if isinstance(block, Table) else _docx_paragraph(block)
        if text:
            chunks.append(text + "\n\n")
            length += len(chunks[-1])
    return Extracted(chunks, 0)


def _docx_paragraph(paragraph: "Paragraph") -> str:
    """標題樣式轉成 Markdown 的 `#`，讓 Agent 看得出文件結構（12 §4「依標題結構讀取」）。"""
    text = paragraph.text.strip()
    style = paragraph.style.name if paragraph.style is not None else ""
    if not text or not style:
        return text
    if style == "Title":
        return f"# {text}"
    level = style.removeprefix("Heading ")
    if level != style and level.isdigit():
        return f"{'#' * min(int(level) + 1, 6)} {text}"
    return text


def _docx_table(table: "Table") -> str:
    return "\n".join(_row(cell.text for cell in row.cells) for row in table.rows)


def _xlsx(data: bytes, limit: int) -> Extracted:
    from openpyxl import load_workbook  # 延遲載入；read-only 模式逐列串流（12 §4）

    # data_only：公式讀快取的計算結果，不是公式本身
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheets = workbook.worksheets
        chunks: list[str] = []
        length = 0
        for number, sheet in enumerate(sheets, 1):
            if length >= limit:
                break
            lines = [f"〔工作表 {number}：{sheet.title}〕"]
            size = len(lines[0])
            for row_number, values in enumerate(sheet.iter_rows(values_only=True), 1):
                if length + size >= limit:
                    break
                line = _xlsx_row(row_number, values)
                if line:
                    lines.append(line)
                    size += len(line) + 1
            chunks.append("\n".join(lines) + "\n\n")
            length += len(chunks[-1])
        return Extracted(chunks, len(sheets))
    finally:
        workbook.close()


def _xlsx_row(row_number: int, values: Iterable[Any]) -> str:
    """`列 3：品名 | 數量 | 單價`；空白列略過，所以標上列號，Agent 才對得到原本的位置。"""
    cells = ["" if value is None else str(value) for value in values]
    while cells and not cells[-1].strip():
        cells.pop()
    return f"列 {row_number}：{_row(cells)}" if cells else ""


def _pptx(data: bytes, limit: int) -> Extracted:
    from pptx import Presentation  # 延遲載入（12 §4）

    slides = Presentation(io.BytesIO(data)).slides
    chunks: list[str] = []
    length = 0
    for number, slide in enumerate(slides, 1):
        if length >= limit:
            break
        lines = [f"〔投影片 {number}〕"]
        title = slide.shapes.title
        if title is not None and title.text_frame.text.strip():
            lines.append(f"標題：{_one_line(title.text_frame.text)}")
        for shape in _shapes(slide.shapes):
            if title is not None and shape.shape_id == title.shape_id:
                continue
            lines.extend(_shape_lines(shape))
        if slide.has_notes_slide:
            frame = slide.notes_slide.notes_text_frame
            notes = frame.text.strip() if frame is not None else ""
            if notes:
                lines.append(f"備忘稿：{notes}")
        chunks.append("\n".join(lines) + "\n\n")
        length += len(chunks[-1])
    return Extracted(chunks, len(slides))


def _shapes(shapes: Iterable["BaseShape"]) -> Iterator["BaseShape"]:
    """群組裡的圖形也要讀到。"""
    from pptx.shapes.group import GroupShape

    for shape in shapes:
        if isinstance(shape, GroupShape):
            yield from _shapes(shape.shapes)
        else:
            yield shape


def _shape_lines(shape: "BaseShape") -> list[str]:
    from pptx.shapes.autoshape import Shape
    from pptx.shapes.graphfrm import GraphicFrame

    if isinstance(shape, GraphicFrame) and shape.has_table:
        return [_row(cell.text for cell in row.cells) for row in shape.table.rows]
    if isinstance(shape, Shape) and shape.has_text_frame:
        return [line.strip() for line in shape.text_frame.text.splitlines() if line.strip()]
    return []
