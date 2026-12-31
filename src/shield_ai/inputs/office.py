"""Word / Excel / PowerPoint 抽字（docs/12-attachments-and-media.md §4）。

docx / xlsx / pptx 是 zip 裡的 XML（Office Open XML），只用標準函式庫的 `zipfile` 與
`xml.etree` 讀：`python-docx`、`openpyxl`、`python-pptx` 連同 `lxml`、`Pillow` 會讓主機的相依
多約 40 MB，超過磁碟預算（09 §4），載入後記憶體也多約 25 MB（#282）。Excel 的工作表逐列串流。
抽出的文字是不可信的外部內容，照舊由 `read_attachment` 包成 untrusted、經過輸入審查。
"""

import io
import posixpath
import re
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import groupby
from typing import Literal
from xml.etree import ElementTree

from shield_ai.inputs.equation import EQUATION, equation
from shield_ai.inputs.hyperlinks import LinkTargets
from shield_ai.inputs.numbering import Numbering, read_numbering
from shield_ai.inputs.superscript import superscript

Format = Literal["docx", "xlsx", "pptx"]
Element = ElementTree.Element
DOCUMENT = "word/document.xml"

_MAIN_PARTS: dict[str, Format] = {
    DOCUMENT: "docx",
    "xl/workbook.xml": "xlsx",
    "ppt/presentation.xml": "pptx",
}
LABELS: dict[Format, str] = {"docx": "Word 文件", "xlsx": "Excel 試算表", "pptx": "PowerPoint 簡報"}
UNITS: dict[Format, tuple[str, str]] = {"xlsx": ("個", "工作表"), "pptx": ("張", "投影片")}
"""分段的單位（量詞、名稱）：投影片、工作表各一段，`read_attachment` 可以用 page 跳過去；
Word 不分段。"""
STREAMED = ("xl/worksheets/", DOCUMENT)
"""逐列、逐段串流，讀過就丟的部分（呼叫端整份載入的 XML 大小上限不算它們）。"""

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"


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
    """抽字；壞掉的檔案會丟出 zip、XML 或缺少部分的各種例外，由呼叫端處理。"""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if fmt == "docx":
            return _docx(archive, limit)
        if fmt == "xlsx":
            return _xlsx(archive, limit)
        return _pptx(archive, limit)


_STRICT = "{http://purl.oclc.org/ooxml/"
"""「Strict Open XML」存檔的命名空間開頭；結構和一般存檔相同，只有命名空間不同。"""


def _usual_name(name: str) -> str:
    """Strict 的標籤、屬性名稱 → 一般存檔的，例如 `…/ooxml/wordprocessingml/main}p`。"""
    if not name.startswith(_STRICT):
        return name
    family, _, rest = name.removeprefix(_STRICT).partition("/")
    return f"{{http://schemas.openxmlformats.org/{family}/2006/{rest}"


def _usual_names(element: Element) -> None:
    if element.tag.startswith(_STRICT):
        element.tag = _usual_name(element.tag)
        for name in [name for name in element.attrib if name.startswith(_STRICT)]:
            element.set(_usual_name(name), element.attrib.pop(name))


def _xml(archive: zipfile.ZipFile, name: str) -> Element:
    root = ElementTree.fromstring(archive.read(name))
    if root.tag.startswith(_STRICT):
        for element in root.iter():
            _usual_names(element)
    return root


MAX_DEPTH = 1_000
"""串流時 XML 的巢狀深度上限：正常的 Office 檔不到 20 層，太深就當壞檔。"""


def _stream(archive: zipfile.ZipFile, path: str, tags: tuple[str, ...]) -> Iterator[Element]:
    """依序讀出 `tags` 的元素（不含包在另一個 `tags` 裡的），讀完就從樹上拿掉。

    只 `clear()` 不夠：清空的元素還掛在父節點上，幾百萬個空段落照樣撐爆記憶體。不在
    `tags` 裡的元素（書籤、校對標記、自訂標籤）讀完也拿掉，樹上只留目前這條祖先鏈。
    """
    parents: list[Element] = []
    inside = 0  # 目前在幾層 `tags` 元素裡面：用計數器，不要每次掃祖先鏈（深巢狀會變 O(n²)）
    with archive.open(path) as stream:
        for event, element in ElementTree.iterparse(stream, events=("start", "end")):
            if event == "start":
                _usual_names(element)
                parents.append(element)
                inside += element.tag in tags
                if len(parents) > MAX_DEPTH:
                    raise ValueError("XML 巢狀太深")
                continue
            parents.pop()
            if element.tag in tags:
                inside -= 1
            if inside:
                continue  # 段落裡的文字等元素，跟著段落一起丟
            if element.tag in tags:
                yield element
            if parents:  # 不是 `tags` 的兄弟元素（書籤、校對標記…）也要丟
                parents[-1].remove(element)


def _relationships(archive: zipfile.ZipFile, part: str) -> list[Element]:
    folder, name = posixpath.split(part)
    rels = posixpath.join(folder, "_rels", f"{name}.rels")
    if rels not in archive.namelist():
        return []
    return list(_xml(archive, rels).iter(f"{_REL}Relationship"))


def _urls(archive: zipfile.ZipFile, part: str) -> dict[str, str]:
    """部分連到外面的超連結：`rId` → 網址。"""
    return {
        rel.get("Id", ""): rel.get("Target", "")
        for rel in _relationships(archive, part)
        if rel.get("TargetMode") == "External"
    }


def _targets(archive: zipfile.ZipFile, part: str) -> dict[str, tuple[str, str]]:
    """部分的關聯：`rId` → （類型的最後一段，例如 `slide`；zip 裡的路徑）。"""
    folder = posixpath.dirname(part)
    result = {}
    for rel in _relationships(archive, part):
        if rel.get("TargetMode") == "External":
            continue
        target = rel.get("Target", "")
        path = target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target)
        kind = rel.get("Type", "").rsplit("/", 1)[-1]
        result[rel.get("Id", "")] = (kind, posixpath.normpath(path))
    return result


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _row(cells: Iterable[str]) -> str:
    return " | ".join(_one_line(cell) for cell in cells)


MAX_REPEATED_CHARS = 100
"""往下合併的儲存格，內容不超過這個字數才在每一列重複（和網頁的表格一樣）。"""


def _repeated(above: dict[int, str], column: int, text: str, continued: bool) -> str:
    """往下合併的儲存格（`continued`）補上面那一格的內容；`above` 記著每一欄最近的內容。"""
    if continued:
        return above.get(column, "")
    above[column] = text if len(text) <= MAX_REPEATED_CHARS else ""
    return text


# ── Word ────────────────────────────────────────────────────────────────────


def _docx(archive: zipfile.ZipFile, limit: int) -> Extracted:
    names = archive.namelist()
    styles, numbers = (
        _xml(archive, part) if part in names else None
        for part in ("word/styles.xml", "word/numbering.xml")
    )
    headings = _heading_styles(styles)
    numbering = read_numbering(styles, numbers)
    urls, links = _urls(archive, DOCUMENT), LinkTargets()
    chunks: list[str] = []
    length = 0
    for block in _docx_blocks(archive):
        if length >= limit:
            break
        _show_docx_links(block, urls, links)
        is_table = block.tag == f"{_W}tbl"
        text = (
            _docx_table(block, numbering)
            if is_table
            else _docx_paragraph(block, headings, numbering)
        )
        if text:
            chunks.append(text + "\n\n")
            length += len(chunks[-1])
    return Extracted(chunks, 0)


def _show_docx_links(block: Element, urls: dict[str, str], links: LinkTargets) -> None:
    """超連結的文字看不出目的地時，把網址接在最後一段文字後面。"""
    for link in block.iter(f"{_W}hyperlink"):
        texts = list(link.iter(f"{_W}t"))
        if texts and (url := urls.get(link.get(f"{_R}id", ""))):
            shown = "".join(t.text or "" for t in texts)
            texts[-1].text = (texts[-1].text or "") + links.suffix(shown, url)


def _heading_styles(styles: Element | None) -> dict[str, int]:
    """樣式 id → Markdown 的 `#` 數：「Title」是 1，「heading N」是 N+1。

    中文版 Word 的樣式 id 可能是「1」，但 `w:name` 一律是英文的內建名稱。
    """
    if styles is None:
        return {}
    levels = {}
    for style in styles.iter(f"{_W}style"):
        style_name = style.find(f"{_W}name")
        name = (style_name.get(f"{_W}val", "") if style_name is not None else "").lower()
        level = name.removeprefix("heading ")
        if name == "title":
            levels[style.get(f"{_W}styleId", "")] = 1
        elif level != name and level.isdigit():
            levels[style.get(f"{_W}styleId", "")] = min(int(level) + 1, 6)
    return levels


def _docx_blocks(archive: zipfile.ZipFile) -> Iterator[Element]:
    """本文裡依序的段落與表格（不含表格裡的段落），逐段串流；內容控制項（`w:sdt`）裡的也讀得到。"""
    return _stream(archive, DOCUMENT, (f"{_W}p", f"{_W}tbl"))


_SKIPPED = (f"{_MC}Fallback", f"{_W}moveFrom", f"{_W}rt")
"""不讀的內容：文字方塊給舊版 Word 的備用版本、追蹤修訂中搬走的原文（新位置還有一份），以及注音。"""
_BOX = f"{_W}txbxContent"


def _walk(root: Element, *leaves: str) -> Iterator[Element]:
    """依文件順序走訪 `root` 底下的元素，略過 `_SKIPPED`；`leaves` 的元素不再往下走。"""
    stack = list(reversed(root))
    while stack:
        element = stack.pop()
        if element.tag in _SKIPPED:
            continue
        yield element
        if element.tag not in leaves:
            stack.extend(reversed(element))


_SYMBOLS = {
    "Wingdings": {0x6F: "☐", 0xA8: "☐", 0xFB: "✗", 0xFC: "✓", 0xFD: "☒", 0xFE: "☑"},
    "Wingdings 2": {0x4F: "✗", 0x50: "✓", 0x51: "☒", 0x52: "☑", 0xA3: "☐"},
}
"""表單常用的勾選符號（`w:sym`：字型與字碼）；其他多半是裝飾，不讀。"""


def _symbol(element: Element) -> str:
    code = int(element.get(f"{_W}char", "0"), 16) & 0xFF  # 有 `F0FE` 與 `00FE` 兩種寫法
    return _SYMBOLS.get(element.get(f"{_W}font", ""), {}).get(code, "")


def _checkbox(element: Element) -> str:
    """舊式表單的核取方塊：沒有動過時只有預設值。"""
    state = element.find(f"{_W}checked")
    if state is None:
        state = element.find(f"{_W}default")
    checked = state is not None and state.get(f"{_W}val", "1") in ("1", "true", "on")
    return "☑" if checked else "☐"


def _append(parts: list[str], text: str, struck: bool, crossed: int) -> int:
    """接上一段文字，刪除線的用 `~~` 包起來。`crossed` 是上一段刪除線文字之後 `parts` 的長度：
    中間沒有別的內容時併成同一段。回傳新的 `crossed`。"""
    if not struck or not text.strip():
        parts.append(text)
        return crossed
    if crossed and crossed == len(parts):
        parts[-1] = f"{parts[-1][:-2]}{text}~~"
    else:
        parts.append(f"~~{text}~~")
    return len(parts)


_OFF = ("0", "false", "off")


def _docx_text(paragraph: Element, numbering: Numbering) -> str:
    """段落文字，前面加上自動編號；刪除的修訂（`w:delText`）不算。裡面的文字方塊接在後面，每段一行。

    畫了刪除線的文字用 `~~` 包起來，Agent 才不會把作廢的條文、原價當成有效的內容。
    """
    label = numbering.label(paragraph)  # 空的段落也算一號
    parts: list[str] = []
    boxes: list[str] = []
    raised = struck = False
    crossed = 0
    for element in _walk(paragraph, _BOX, EQUATION):
        if element.tag == _BOX:
            boxes += (
                _docx_text(p, numbering) for p in _walk(element, f"{_W}p") if p.tag == f"{_W}p"
            )
        elif element.tag == f"{_W}r":
            raised = struck = False
        elif element.tag in (f"{_W}strike", f"{_W}dstrike"):
            struck = struck or element.get(f"{_W}val") not in _OFF
        elif element.tag == f"{_W}vertAlign":
            raised = element.get(f"{_W}val") == "superscript"
        elif element.tag == f"{_W}t":
            text = element.text or ""
            text = superscript(text) if raised else text
            crossed = _append(parts, text, struck, crossed)
        elif element.tag == EQUATION:
            parts.append(equation(element))
        elif element.tag == f"{_W}noBreakHyphen":
            parts.append("-")  # Ctrl+Shift+- 打的連字號，電話號碼常用；不是文字而是一個元素
        elif element.tag == f"{_W}sym":
            parts.append(_symbol(element))
        elif element.tag == f"{_W}checkBox":
            parts.append(_checkbox(element))
        elif element.tag in (f"{_W}tab", f"{_W}ptab"):
            parts.append("\t")
        elif element.tag in (f"{_W}br", f"{_W}cr"):
            parts.append("\n")
    text = "".join(parts).strip()
    if text and label:
        text = f"{label} {text}"
    return "\n".join(line for line in (text, *boxes) if line)


def _docx_paragraph(paragraph: Element, headings: dict[str, int], numbering: Numbering) -> str:
    """標題樣式轉成 Markdown 的 `#`，讓 Agent 看得出文件結構（12 §4「依標題結構讀取」）。"""
    text = _docx_text(paragraph, numbering)
    style = paragraph.find(f"{_W}pPr/{_W}pStyle")
    level = headings.get(style.get(f"{_W}val", "")) if style is not None else None
    return f"{'#' * level} {text}" if text and level else text


MAX_SPAN = 63
"""Word 表格的欄數上限；壞檔寫了很大的數字時不要補出上億格。"""


def _span(element: Element | None, default: int) -> int:
    """跨幾欄（`w:gridSpan`、`w:gridBefore`）。"""
    value = "" if element is None else element.get(f"{_W}val", "")
    return min(int(value), MAX_SPAN) if value.isdecimal() else default


def _docx_table(table: Element, numbering: Numbering) -> str:
    """每列一行；儲存格裡的表格併進那一格，不另外成列。

    橫向合併的儲存格後面還有其他格時補上空格，欄位才對得到標題；往下合併的每一列都補上內容。
    """
    tr, tc, p = f"{_W}tr", f"{_W}tc", f"{_W}p"
    rows = []
    above: dict[int, str] = {}
    for row in _walk(table, tr):
        if row.tag != tr:
            continue
        cells: list[str] = []
        skipped = _span(row.find(f"{_W}trPr/{_W}gridBefore"), 0)
        for cell in _walk(row, tc):
            if cell.tag != tc:
                continue
            cells += [""] * skipped
            text = " ".join(_docx_text(e, numbering) for e in _walk(cell, p) if e.tag == p)
            merge = cell.find(f"{_W}tcPr/{_W}vMerge")
            continued = merge is not None and merge.get(f"{_W}val") != "restart"
            cells.append(_repeated(above, len(cells), text, continued))
            skipped = _span(cell.find(f"{_W}tcPr/{_W}gridSpan"), 1) - 1
        rows.append(_row(cells))
    return "\n".join(rows)


# ── Excel ───────────────────────────────────────────────────────────────────

_BUILTIN_DATES = {*range(14, 23), 45, 47, *range(27, 37), *range(50, 59)}
_BUILTIN_DURATION = 46
"""內建的日期時間格式編號（ECMA-376 §18.8.30）；46 是 `[h]:mm:ss`。27–36、50–58 是中文版
Excel 的日期（`yyyy"年"m"月"d"日"`、民國年），檔案裡通常只有編號、沒有格式代碼。"""
_DURATION = re.compile(r"\[(h+|m+|s+)\]", re.IGNORECASE)
"""時數格式（`[h]:mm`）：累計的時間，可以超過 24 小時，不是日期。"""
_QUOTED = re.compile(r'"[^"]*"|\\.')
_LITERALS = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')
"""格式代碼裡的字面文字與色彩、條件（`"元"`、`[Red]`），判斷是不是日期時要先拿掉。"""
_PADDED = re.compile(r"\(?0[0() -]*0")
"""補零的格式（`00000`、`0000-000-000`）：郵遞區號、員工編號、電話常用，存的數字沒有開頭的 0。"""
_EPOCH = datetime(1899, 12, 30)
_EPOCH_1904 = datetime(1904, 1, 1)
"""`workbookPr` 標了 `date1904` 的檔案（舊版 Mac Excel）從這天起算。"""


@dataclass(frozen=True, slots=True)
class _Formats:
    """數字要轉成日期、時間、時數或補零的儲存格樣式編號，不然 Agent 只看到 46000 這種序號。"""

    epoch: datetime
    dates: set[int]
    durations: set[int]
    padded: dict[int, str]
    """補零的格式，例如 `0000-000-000`。"""
    struck: set[int]
    """整格畫了刪除線的樣式。"""


def _xlsx(archive: zipfile.ZipFile, limit: int) -> Extracted:
    workbook = "xl/workbook.xml"
    targets = _targets(archive, workbook)
    root = _xml(archive, workbook)
    properties = root.find(f"{_S}workbookPr")
    is_1904 = properties is not None and properties.get("date1904") in ("1", "true")
    epoch = _EPOCH_1904 if is_1904 else _EPOCH
    sheets = [
        (sheet.get("name", ""), targets[rid][1])
        for sheet in root.iter(f"{_S}sheet")
        if (rid := sheet.get(f"{_R}id", "")) in targets and targets[rid][0] == "worksheet"
    ]
    parts = dict(targets.values())
    strings = _shared_strings(archive, parts.get("sharedStrings"))
    formats = _formats(archive, parts.get("styles"), epoch)
    chunks: list[str] = []
    length = 0
    for number, (title, path) in enumerate(sheets, 1):
        if length >= limit:
            break
        lines = [f"〔工作表 {number}：{title}〕"]
        size = len(lines[0])
        for line in _sheet_rows(archive, path, strings, formats):
            if length + size >= limit:
                break
            lines.append(line)
            size += len(line) + 1
        chunks.append("\n".join(lines) + "\n\n")
        length += len(chunks[-1])
    return Extracted(chunks, len(sheets))


def _shared_strings(archive: zipfile.ZipFile, path: str | None) -> list[str]:
    if path is None:
        return []
    return [_rich_text(item) for item in _xml(archive, path).iter(f"{_S}si")]


def _is_struck(font: Element | None) -> bool:
    strike = None if font is None else font.find(f"{_S}strike")
    return strike is not None and strike.get("val", "1") not in ("0", "false")


def _rich_text(item: Element) -> str:
    """整格的文字，或分段設定格式的文字；注音／振假名（`rPh`）不是儲存格的內容。"""
    parts = []
    for child in item:
        if child.tag == f"{_S}t":
            parts.append(child.text or "")
        elif child.tag == f"{_S}r":
            text = child.findtext(f"{_S}t") or ""
            align = child.find(f"{_S}rPr/{_S}vertAlign")
            raised = align is not None and align.get("val") == "superscript"
            text = superscript(text) if raised else text
            struck = text.strip() and _is_struck(child.find(f"{_S}rPr"))
            parts.append(f"~~{text}~~" if struck else text)
    return "".join(parts)


def _formats(archive: zipfile.ZipFile, path: str | None, epoch: datetime) -> _Formats:
    if path is None:
        return _Formats(epoch, set(), set(), {}, set())
    root = _xml(archive, path)
    dates, durations = set(_BUILTIN_DATES), {_BUILTIN_DURATION}
    padded: dict[int, str] = {}
    for fmt in root.iter(f"{_S}numFmt"):
        code, number = fmt.get("formatCode", ""), int(fmt.get("numFmtId", "0"))
        # 檔案自己定義的格式優先於同編號的內建格式
        dates.discard(number)
        durations.discard(number)
        if _DURATION.search(_QUOTED.sub("", code)):
            durations.add(number)
        elif re.search(r"[dmyhs]", _LITERALS.sub("", code).lower()):
            dates.add(number)
        else:
            shown = re.sub(r'[\\"]', "", code.split(";")[0])
            if _PADDED.fullmatch(shown):
                padded[number] = shown
    xfs = root.find(f"{_S}cellXfs")
    styles = list(xfs) if xfs is not None else []
    formats = [int(xf.get("numFmtId", "0")) for xf in styles]
    fonts = root.find(f"{_S}fonts")
    struck = {
        str(i) for i, font in enumerate(fonts if fonts is not None else ()) if _is_struck(font)
    }
    return _Formats(
        epoch,
        {index for index, number in enumerate(formats) if number in dates},
        {index for index, number in enumerate(formats) if number in durations},
        {index: padded[number] for index, number in enumerate(formats) if number in padded},
        {index for index, xf in enumerate(styles) if xf.get("fontId", "0") in struck},
    )


def _moment(value: str, epoch: datetime) -> str:
    """日期序號 → 日期、時間（小於一天的只有時間）；Excel 顯示不出來的（`####`）照原始數字。"""
    seconds = round(float(value) * 86400)  # 浮點誤差取到秒
    if seconds < 0:
        return value
    try:
        moment = epoch + timedelta(seconds=seconds)
    except OverflowError:
        return value
    if seconds < 86400:
        return str(moment.time())
    return str(moment.date()) if moment.time() == datetime.min.time() else str(moment)


def _duration(value: str) -> str:
    """`1.0625` → `25:30:00`。"""
    seconds = round(float(value) * 86400)
    sign, seconds = "-" if seconds < 0 else "", abs(seconds)
    return f"{sign}{seconds // 3600}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def _pad(value: str, shape: str) -> str:
    """`912345678` 照 `0000-000-000` 顯示成 `0912-345-678`；位數比格式多時，多的放在最前面。"""
    digits = list(value.zfill(shape.count("0")))
    shown = [digits.pop() if char == "0" else char for char in reversed(shape)]
    return "".join([*digits, *reversed(shown)])


MAX_COLUMNS = 16_384
"""Excel 的欄數上限（`XFD`）。"""


def _column(reference: str) -> int:
    """`C12` → 2。超過 Excel 的欄數上限就當壞檔：照欄號補空格，`ZZZZZ1` 會補出上億格。"""
    number = 0
    for char in reference:
        if not char.isalpha():
            break
        number = number * 26 + ord(char.upper()) - 64
    if not 1 <= number <= MAX_COLUMNS:
        raise ValueError(f"欄號超出範圍：{reference}")
    return number - 1


def _cell_value(cell: Element, strings: list[str], formats: _Formats) -> str:
    kind = cell.get("t", "n")
    if kind == "inlineStr":
        inline = cell.find(f"{_S}is")
        return "" if inline is None else _rich_text(inline)
    value = cell.findtext(f"{_S}v")
    # 沒有快取計算結果的公式（不是 Excel 存的檔）讀不到值：沒有 `<v>`，或 openpyxl 寫的空 `<v/>`
    if not value:
        return ""
    if kind == "s":
        return strings[int(value)]
    if kind == "b":
        return "TRUE" if value == "1" else "FALSE"
    style = int(cell.get("s", "0"))
    if kind == "n" and style in formats.dates:
        return _moment(value, formats.epoch)
    if kind == "n" and style in formats.durations:
        return _duration(value)
    if kind == "n" and style in formats.padded and value.isdecimal():
        return _pad(value, formats.padded[style])
    if kind == "n" and re.fullmatch(r"-?[0-9]+\.[0-9]{12,}", value):
        return format(float(value), ".15g")  # `0.30000000000000004`：Excel 最多只顯示 15 位
    return value


_SHEET_END = re.compile(rb"</(?:\w+:)?sheetData>")
_MERGE = re.compile(rb'mergeCell\s[^>]*?\bref="([A-Z]{1,3})([0-9]{1,7}):[A-Z]{1,3}([0-9]{1,7})"')
_CHUNK = 1024 * 1024


def _merged_down(archive: zipfile.ZipFile, path: str) -> dict[int, list[tuple[int, int]]]:
    """往下合併的儲存格：開始的列號 → （第幾欄、最後一列）。

    合併的範圍寫在所有列的後面，要先讀過一次；只搜尋位元組，不解析 XML，大檔案才不會慢一倍。
    """
    merged: dict[int, list[tuple[int, int]]] = {}
    with archive.open(path) as stream:
        tail = b""
        while chunk := stream.read(_CHUNK):
            tail = tail[-64:] + chunk
            if end := _SHEET_END.search(tail):
                tail = tail[end.end() :] + stream.read(_CHUNK)
                for column, first, last in _MERGE.findall(tail):
                    if int(last) > int(first):
                        at = (_column(column.decode()), int(last))
                        merged.setdefault(int(first), []).append(at)
                break
    return merged


def _sheet_rows(
    archive: zipfile.ZipFile, path: str, strings: list[str], formats: _Formats
) -> Iterator[str]:
    """`列 3：品名 | 數量 | 單價`；空白列略過，所以標上列號，Agent 才對得到原本的位置。

    往下合併的文字、日期每一列都補上；其他數字不補，加總才不會重複算（#529）。
    """
    merged = _merged_down(archive, path)
    above: dict[int, tuple[int, str]] = {}
    """目前往下合併的欄位：第幾欄 → （最後一列、內容）。"""
    for row in _stream(archive, path, (f"{_S}row",)):
        cells: list[str] = []
        number = int(row.get("r", "0"))
        starts = dict(merged.get(number, ()))
        above = {column: merge for column, merge in above.items() if merge[0] >= number}
        for cell in row.iter(f"{_S}c"):
            reference = cell.get("r")
            column = _column(reference) if reference else len(cells)
            if column >= MAX_COLUMNS:
                raise ValueError("欄數超出範圍")
            cells.extend([""] * (column + 1 - len(cells)))
            text = _cell_value(cell, strings, formats)
            # 作廢的品項、原價：和 Word 一樣標示出來（#503）；只劃掉一部分的已經標好
            if text.strip() and int(cell.get("s", "0")) in formats.struck and "~~" not in text:
                text = f"~~{text}~~"
            cells[column] = text
            is_date = int(cell.get("s", "0")) in formats.dates
            is_text = cell.get("t") in ("s", "str", "inlineStr")
            if column in starts and (is_text or is_date) and len(text) <= MAX_REPEATED_CHARS:
                above[column] = (starts[column], text)
        while cells and not cells[-1].strip():
            cells.pop()
        if cells:
            for column, (_, text) in above.items():
                cells.extend([""] * (column + 1 - len(cells)))
                cells[column] = text
            yield f"列 {row.get('r', '')}：{_row(cells)}"


# ── PowerPoint ──────────────────────────────────────────────────────────────


def _pptx(archive: zipfile.ZipFile, limit: int) -> Extracted:
    presentation = "ppt/presentation.xml"
    targets = _targets(archive, presentation)
    slides = [
        targets[rid][1]
        for slide in _xml(archive, presentation).iter(f"{_P}sldId")
        if (rid := slide.get(f"{_R}id", "")) in targets
    ]
    links = LinkTargets()
    chunks: list[str] = []
    length = 0
    for number, path in enumerate(slides, 1):
        if length >= limit:
            break
        slide_root = _xml(archive, path)
        _show_pptx_links(slide_root, _urls(archive, path), links)
        lines = [f"〔投影片 {number}〕", *_slide_lines(slide_root)]
        related = _targets(archive, path).values()
        notes = next((part for kind, part in related if kind == "notesSlide"), None)
        if notes is not None:
            # 備忘稿頁的其他圖形是投影片縮圖、頁碼，只讀內文版面配置區
            text = "\n".join(_shape_lines(_shapes_of(_xml(archive, notes)), body_only=True))
            if text:
                lines.append(f"備忘稿：{text}")
        chunks.append("\n".join(lines) + "\n\n")
        length += len(chunks[-1])
    return Extracted(chunks, len(slides))


def _show_pptx_links(root: Element, urls: dict[str, str], links: LinkTargets) -> None:
    """和 Word 一樣；一個連結可能拆成連續好幾段文字，各自指到同一個 `r:id`。"""

    def target(run: Element) -> str:
        click = run.find(f"{_A}rPr/{_A}hlinkClick")
        return "" if click is None else urls.get(click.get(f"{_R}id", ""), "")

    for paragraph in root.iter(f"{_A}p") if urls else ():
        for url, runs in groupby(paragraph.findall(f"{_A}r"), key=target):
            texts = [t for run in runs for t in run.findall(f"{_A}t")]
            if url and texts:
                shown = "".join(t.text or "" for t in texts)
                texts[-1].text = (texts[-1].text or "") + links.suffix(shown, url)


def _shapes_of(root: Element) -> list[Element]:
    tree = root.find(f"{_P}cSld/{_P}spTree")
    return list(_shapes(tree)) if tree is not None else []


def _shapes(tree: Element) -> Iterator[Element]:
    """依序的圖形；群組裡的也要讀到。"""
    for child in tree:
        if child.tag == f"{_P}grpSp":
            yield from _shapes(child)
        elif child.tag == f"{_MC}AlternateContent":
            # 有公式的文字方塊放在這裡面；`Fallback` 是給舊版的圖片，不讀
            for choice in child.findall(f"{_MC}Choice")[:1]:
                yield from _shapes(choice)
        elif child.tag in (f"{_P}sp", f"{_P}graphicFrame"):
            yield child


def _placeholder(shape: Element) -> str | None:
    """版面配置區的類型（`title`、`body`…）；不是版面配置區就回傳 None。"""
    ph = shape.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
    return None if ph is None else ph.get("type", "body")


def _paragraphs(body: Element) -> list[str]:
    lines = []
    for paragraph in body.iter(f"{_A}p"):
        parts: list[str] = []
        raised = struck = False
        crossed = 0
        for element in paragraph.iter():
            if element.tag in (f"{_A}r", f"{_A}fld"):
                raised = struck = False
            elif element.tag == f"{_A}rPr":
                raised = element.get("baseline", "0")[:1] not in ("0", "-")  # 上移的百分比
                struck = element.get("strike", "noStrike") != "noStrike"
            elif element.tag == f"{_A}t":
                text = element.text or ""
                text = superscript(text) if raised else text
                crossed = _append(parts, text, struck, crossed)
            elif element.tag == f"{_A}br":
                parts.append("\n")
            elif element.tag == EQUATION:
                parts.append(equation(element))
        lines += [line.strip() for line in "".join(parts).splitlines() if line.strip()]
    return lines


def _pptx_table(shape: Element) -> list[str]:
    """每列一行；往下合併的儲存格每一列都補上內容。"""
    above: dict[int, str] = {}
    return [
        _row(
            _repeated(
                above, column, " ".join(_paragraphs(cell)), cell.get("vMerge") in ("1", "true")
            )
            for column, cell in enumerate(row.iter(f"{_A}tc"))
        )
        for row in shape.iter(f"{_A}tr")
    ]


def _shape_lines(shapes: Iterable[Element], *, body_only: bool = False) -> list[str]:
    lines: list[str] = []
    for shape in shapes:
        if shape.tag == f"{_P}graphicFrame":
            if not body_only:
                lines += _pptx_table(shape)
            continue
        body = shape.find(f"{_P}txBody")
        if body is not None and (not body_only or _placeholder(shape) == "body"):
            lines += _paragraphs(body)
    return lines


def _slide_lines(root: Element) -> list[str]:
    # 頁碼不是內容，〔投影片 N〕已經有了
    shapes = [s for s in _shapes_of(root) if _placeholder(s) != "sldNum"]
    title = next((s for s in shapes if _placeholder(s) in ("title", "ctrTitle")), None)
    if title is None:
        return _shape_lines(shapes)
    body = title.find(f"{_P}txBody")
    text = " ".join(_paragraphs(body)) if body is not None else ""
    rest = _shape_lines(s for s in shapes if s is not title)
    return [f"標題：{text}", *rest] if text else rest
