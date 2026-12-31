"""Markdown 的表格轉成 Excel 檔（#711，docs/12-attachments-and-media.md §4）。

一個標題加一個表格是一個工作表。欄名一定在第 1 列、資料從第 2 列開始，模型寫公式時才算得準；
表格以外的文字放在表格下面。數字、金額、百分比、日期存成真的數值；0 開頭或超過 15 位的
（電話、學號、卡號）保留成文字。公式見 `formula.py`。
"""

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import NamedTuple
from xml.sax.saxutils import escape, quoteattr

from shield_ai.tools.charts import (
    CHART_TAG,
    TOTAL,
    Chart,
    Kind,
    Look,
    chart_frame,
    chart_tag,
    chart_xml,
    pick,
)
from shield_ai.tools.formula import (
    DAY_ZERO,
    FUNCTIONS,
    Calculator,
    Cell,
    Format,
    Formula,
    FormulaError,
    Number,
    column_name,
    display,
    format_code,
    normalized,
)
from shield_ai.tools.office import (
    DIVIDER,
    INVALID,
    OFFICE,
    PACKAGE,
    Unfit,
    package,
    plain,
    table_cells,
)
from shield_ai.tools.palette import PALETTES, Palette, choose

MAX_CELL_CHARS = 32_767
MAX_COLUMNS = 16_384
"""Excel 的上限，超過會說檔案損毀。"""
MAX_WIDTH = 50
MAX_RESULTS = 20

_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$", re.MULTILINE)
_FENCE = re.compile(r"\s*(?:`{3,}|~{3,})")
_NUMBER = re.compile(
    r"(-?)(NT\$|US\$|HK\$|[$¥￥€£])?\s?(\d{1,3}(?:,\d{3})+|0|[1-9]\d*)(?:\.(\d{1,10}))?\s?([%％元]?)"
)
_DATE = re.compile(r"(\d{4})([-/])(\d{1,2})\2(\d{1,2})")
_FIRST_DAY = dt.date(1900, 3, 1)
"""更早的日期 Excel 會差一天（它以為 1900 年是閏年），所以留成文字。"""
_RATIO = re.compile(r"[%％]|[佔占]比|比例|比率|百分比|率$")


class Workbook(NamedTuple):
    data: bytes
    results: tuple[str, ...]
    """最後幾個公式的結果，例如 `支出!E4 = 3,637.5`：模型在回答裡要用同樣的數字。"""
    advice: tuple[str, ...] = ()


@dataclass(slots=True)
class _Sheet:
    name: str
    rows: list[list[Cell]] = field(default_factory=list)
    """第一列是欄名；沒有表格時是空的。"""
    notes: list[str] = field(default_factory=list)
    chart: Kind | None = None
    columns: list[str] = field(default_factory=list)
    """圖表要用的欄名；空的就自己判斷。"""
    open: bool = False
    """後面的表格列還接在這個表格下面；中間有其他文字就不接。"""


def to_xlsx(markdown: str) -> Workbook:
    """轉成 .xlsx。沒有表格、公式有問題時丟出 `ValueError`，訊息給模型看。"""
    markdown = INVALID.sub("", markdown)
    palette, advice = PALETTES["ocean"], tuple[str, ...]()
    if first := _HEADING.search(markdown):
        chart = "".join(one[0] for one in CHART_TAG.finditer(first[1]))
        title, palette, advice = choose(CHART_TAG.sub("", first[1]))
        markdown = f"{markdown[: first.start(1)]}{title}{chart}{markdown[first.end(1) :]}"
    sheets = _read(markdown)
    if not any(sheet.rows for sheet in sheets):
        raise ValueError("Excel 檔至少要有一個 Markdown 表格")
    _name(sheets)
    made = _save(sheets, palette)
    return made._replace(advice=advice + made.advice)


def chart_data(kind: Kind, columns: list[str], rows: list[list[str]]) -> tuple[Chart, str, bytes]:
    """簡報的圖表：要畫的資料、工作表名稱、內嵌的 Excel 檔。

    在 PowerPoint 按「編輯資料」打開的就是內嵌的檔案。
    """
    header = [plain(cell) for cell in rows[0]]
    sheet = _Sheet("資料", [[*header], *([_cell(cell) for cell in row] for row in rows[1:])])
    chart = _picked(kind, columns, sheet, _calculate(sheet, []))
    return chart, sheet.name, _save([sheet], PALETTES["ocean"]).data


def _save(sheets: list[_Sheet], palette: Palette) -> Workbook:
    styles = _Styles(palette)
    results: list[str] = []
    notes: list[str] = []
    drawings: dict[int, str] = {}
    colours = (palette.main, palette.accent, palette.mute)
    look = Look(colours, palette.text, palette.soft, "FFFFFF", 11)
    bodies: list[str] = []
    for at, sheet in enumerate(sheets, 1):
        calculated = _calculate(sheet, results)
        if sheet.chart:
            try:
                chart = _picked(sheet.chart, sheet.columns, sheet, calculated)
                drawings[at] = chart_xml(chart, sheet.name, look)
            except Unfit as reason:
                notes.append(f"工作表「{sheet.name}」沒有畫圖表：{reason}")
        bodies.append(_worksheet(sheet, calculated, styles, drawn=at in drawings))
    numbered = range(1, len(sheets) + 1)
    parts = {
        "[Content_Types].xml": _content_types(len(sheets), list(drawings)),
        "_rels/.rels": _relations([("workbook", "officeDocument", "xl/workbook.xml")]),
        "xl/workbook.xml": f"<workbook {_NAMESPACES}><sheets>"
        + "".join(
            f'<sheet name={quoteattr(sheet.name)} sheetId="{at}" r:id="sheet{at}"/>'
            for at, sheet in enumerate(sheets, 1)
        )
        + '</sheets><calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>',
        "xl/_rels/workbook.xml.rels": _relations(
            [(f"sheet{at}", "worksheet", f"worksheets/sheet{at}.xml") for at in numbered]
            + [("styles", "styles", "styles.xml")]
        ),
        "xl/styles.xml": styles.xml(),
        **{f"xl/worksheets/sheet{at}.xml": xml for at, xml in enumerate(bodies, 1)},
    }
    for at, xml in drawings.items():
        parts[f"xl/worksheets/_rels/sheet{at}.xml.rels"] = _relations(
            [("drawing", "drawing", f"../drawings/drawing{at}.xml")]
        )
        parts[f"xl/drawings/drawing{at}.xml"] = _drawing(sheets[at - 1])
        parts[f"xl/drawings/_rels/drawing{at}.xml.rels"] = _relations(
            [("chart", "chart", f"../charts/chart{at}.xml")]
        )
        parts[f"xl/charts/chart{at}.xml"] = xml
    return Workbook(package(parts), tuple(results[-MAX_RESULTS:]), tuple(notes))


def _read(markdown: str) -> list[_Sheet]:
    sheets = [_Sheet("")]
    lines = markdown.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        following = lines[index + 1] if index + 1 < len(lines) else ""
        index += 1
        sheet = sheets[-1]
        if not line.strip() or _FENCE.match(line):
            continue
        if heading := _HEADING.match(line):
            title, chart, columns = chart_tag(heading[1])
            sheets.append(_Sheet(plain(title), chart=chart, columns=columns))
        elif "|" in line and DIVIDER.match(following):
            if sheet.rows:  # 同一個標題下的第二個表格
                sheet = _Sheet(sheet.name)
                sheets.append(sheet)
            sheet.rows.append([plain(cell) for cell in table_cells(line)])
            sheet.open = True
            index += 1
        elif "|" in line and sheet.open:
            sheet.rows.append([_cell(cell) for cell in table_cells(line)])
        else:
            sheet.notes.append(plain(line.strip()))
            sheet.open = False
    return [sheet for sheet in sheets if sheet.rows or sheet.notes]


def _name(sheets: list[_Sheet]) -> None:
    """工作表的名稱：最長 31 字、不能有某些符號、不能重複。"""
    used: set[str] = {"history"}  # Excel 保留的名稱
    for at, sheet in enumerate(sheets, 1):
        cleaned = re.sub(r"[\\/?*\[\]:\s]+", " ", sheet.name).strip(" '")
        base = _shorten(cleaned, 31) or f"工作表{at}"
        name, again = base, 2
        while name.lower() in used:
            name = f"{_shorten(base, 26)} {again}"
            again += 1
        used.add(name.lower())
        sheet.name = name


def _shorten(text: str, limit: int) -> str:
    """Excel 用 UTF-16 算字數，表情符號算 2。"""
    return text.encode("utf-16-le")[: limit * 2].decode("utf-16-le", "ignore").strip(" '")


def _cell(raw: str) -> Cell:
    # 公式先處理：`=A2*B2*C2` 的星號會被當成斜體
    bare = raw.strip("*`").strip() if raw.startswith(("*", "`")) else raw
    if bare.startswith("=") and len(bare) > 1:
        return Formula(bare[1:].replace("\\", ""))
    text = plain(raw)
    if found := _NUMBER.fullmatch(text.replace("\u2212", "-")):
        sign, prefix, whole, decimals, suffix = found.groups(default="")
        digits = whole.replace(",", "")
        if len(digits + decimals) > 15:
            return text
        suffix = suffix.replace("％", "%")
        value = float(f"{sign}{digits}.{decimals or 0}") / (100 if suffix == "%" else 1)
        shown = Format(prefix, "," in whole or bool(prefix), len(decimals), suffix)
        return Number(value, None if shown == Format() else shown)
    if found := _DATE.fullmatch(text):
        year, mark, month, day = found.groups()
        try:
            date = dt.date(int(year), int(month), int(day))
        except ValueError:
            return text
        if date >= _FIRST_DAY:
            code = f"yyyy{mark}{'m' * len(month)}{mark}{'d' * len(day)}"
            return Number((date - DAY_ZERO).days, Format(date=code))
    return text


def _picked(
    kind: Kind, columns: list[str], sheet: _Sheet, calculated: dict[tuple[int, int], Number]
) -> Chart:
    header = [str(cell) for cell in sheet.rows[0]] if sheet.rows else []
    rows = [
        [calculated.get((y, x)) or cell for x, cell in enumerate(row)]
        for y, row in enumerate(sheet.rows[1:], 1)
    ]
    values = [[cell for cell in row if not isinstance(cell, Formula)] for row in rows]
    return pick(kind, header, values, columns)


def _drawing(sheet: _Sheet) -> str:
    """圖表放在表格右邊，隔一欄、從第 2 列開始（第 1 列是凍結的）；表格往下加資料時不會蓋到。"""
    column = max(len(row) for row in sheet.rows) + 1
    return (
        '<xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><xdr:oneCellAnchor>'
        f"<xdr:from><xdr:col>{column}</xdr:col><xdr:colOff>0</xdr:colOff><xdr:row>1</xdr:row>"
        '<xdr:rowOff>0</xdr:rowOff></xdr:from><xdr:ext cx="6096000" cy="3429000"/>'
        '<xdr:graphicFrame macro=""><xdr:nvGraphicFramePr><xdr:cNvPr id="2" name="圖表"/>'
        '<xdr:cNvGraphicFramePr/></xdr:nvGraphicFramePr><xdr:xfrm><a:off x="0" y="0"/>'
        '<a:ext cx="0" cy="0"/></xdr:xfrm>'
        f"{chart_frame('chart')}</xdr:graphicFrame><xdr:clientData/></xdr:oneCellAnchor>"
        "</xdr:wsDr>"
    )


def _worksheet(
    sheet: _Sheet, calculated: dict[tuple[int, int], Number], styles: "_Styles", *, drawn: bool
) -> str:
    columns = max((len(row) for row in sheet.rows), default=1)
    if columns > MAX_COLUMNS:
        raise ValueError(f"工作表「{sheet.name}」的欄數太多")
    widths = [8.0] * columns
    lines: list[str] = []
    data_end = len(sheet.rows)
    for y, row in enumerate(sheet.rows):
        label = row[0] if isinstance(row[0], str) else ""
        kind = "header" if y == 0 else "total" if TOTAL.fullmatch(label) else "body"
        if kind == "total" and data_end == len(sheet.rows):
            data_end = y
        cells: list[str] = []
        for x in range(columns):
            below_it = (
                sheet.rows[1][x] if y == 0 and data_end > 1 and x < len(sheet.rows[1]) else ""
            )
            looks = "header-number" if isinstance(below_it, Number | Formula) else kind
            value = calculated.get((y, x)) or (row[x] if x < len(row) else "")
            assert not isinstance(value, Formula)
            shown = display(value) if isinstance(value, Number) else value
            longest = max((_width(part) for part in shown.split("\n")), default=0)
            spare = 7 if y == 0 else 4  # 欄名旁邊要放篩選按鈕
            widths[x] = max(widths[x], min(longest + spare, MAX_WIDTH))
            formula = row[x] if (y, x) in calculated else None
            cells.append(_cell_xml(f"{column_name(x)}{y + 1}", value, formula, looks, styles))
        lines.append(f'<row r="{y + 1}">{"".join(cells)}</row>')
    below = len(sheet.rows) + 2 if sheet.rows else 1
    for at, note in enumerate(sheet.notes, below):
        lines.append(f'<row r="{at}">{_cell_xml(f"A{at}", note, None, "note", styles)}</row>')
    frozen = (
        '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" '
        'activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
    )
    filtered = f'<autoFilter ref="A1:{column_name(columns - 1)}{data_end}"/>'
    sizes = "".join(
        f'<col min="{at}" max="{at}" width="{width}" customWidth="1"/>'
        for at, width in enumerate(widths, 1)
    )
    return (
        f"<worksheet {_NAMESPACES}>{frozen if sheet.rows else ''}<cols>{sizes}</cols>"
        f"<sheetData>{''.join(lines)}</sheetData>{filtered if data_end > 1 else ''}"
        f"{'<drawing r:id="drawing"/>' if drawn else ''}</worksheet>"
    )


def _calculate(sheet: _Sheet, results: list[str]) -> dict[tuple[int, int], Number]:
    """算好所有公式，並決定怎麼顯示；同一欄的小數位數一樣。"""
    calculator = Calculator(sheet.rows)
    found: dict[tuple[int, int], Number] = {}
    places: dict[int, int] = {}
    for y, row in enumerate(sheet.rows):
        for x, cell in enumerate(row):
            if not isinstance(cell, Formula):
                continue
            where = f"{sheet.name}!{column_name(x)}{y + 1}"
            try:
                number = calculator.result(y, x)
            except FormulaError as exc:
                raise ValueError(
                    f"{where} 的公式 ={cell.text} 有問題：{exc}。只能用 + - * / 括號、"
                    f"同一個工作表的儲存格，以及 {'、'.join(FUNCTIONS)}；其他的請直接填算好的值"
                ) from None
            except (RecursionError, OverflowError, ArithmeticError):
                raise ValueError(f"{where} 的公式太複雜或數字太大，請直接填算好的值") from None
            assert isinstance(number, Number)
            title = sheet.rows[0][x] if x < len(sheet.rows[0]) else ""
            if number.ratio and not number.format and _RATIO.search(str(title)):
                number = number._replace(format=Format(decimals=1, suffix="%"))
            shown = number.format or Format()
            if not shown.date:
                places[x] = max(places.get(x, 0), _places(number.value, shown))
            found[y, x] = number._replace(format=shown)
    for (y, x), number in found.items():
        shown = number.format or Format()
        if not shown.date:
            found[y, x] = number._replace(format=shown._replace(decimals=places[x]))
        results.append(f"{sheet.name}!{column_name(x)}{y + 1} = {display(found[y, x])}")
    return found


def _places(value: float, shown: Format) -> int:
    """最少要幾位小數才不會少顯示；除不盡的到 2 位，百分比到 1 位。金額只有 0 或 2 位。"""
    value *= 100 if shown.percent else 1
    most = 1 if shown.percent else 2
    steps = (0, 2) if shown.prefix or shown.suffix == "元" else range(most)
    return next((at for at in steps if abs(value - round(value, at)) < 1e-9), most)


def _width(text: str) -> int:
    return sum(2 if ord(letter) > 0x2E7F else 1 for letter in text)


def _cell_xml(
    at: str, value: Number | str, formula: Cell | None, kind: str, styles: "_Styles"
) -> str:
    shown = value.format if isinstance(value, Number) else None
    style = styles.use(kind, format_code(shown))
    if isinstance(value, Number):
        written = f"<f>{escape(normalized(formula))}</f>" if isinstance(formula, Formula) else ""
        return f'<c r="{at}" s="{style}">{written}<v>{value.value!r}</v></c>'
    if not value:
        return f'<c r="{at}" s="{style}"/>'
    if len(value) > MAX_CELL_CHARS:
        raise ValueError(f"{at} 的文字超過 Excel 一格的上限（{MAX_CELL_CHARS:,} 字）")
    text = f'<t xml:space="preserve">{escape(value)}</t>'
    return f'<c r="{at}" s="{style}" t="inlineStr"><is>{text}</is></c>'


_KINDS = {
    # 字型、底色、框線、對齊
    "header": (1, 2, 1, 'vertical="center" wrapText="1"'),
    # 往左縮排：格子右邊有篩選按鈕，會蓋住靠右的欄名
    "header-number": (1, 2, 1, 'horizontal="right" indent="2" vertical="center" wrapText="1"'),
    "body": (0, 0, 1, 'vertical="center" wrapText="1"'),
    "total": (2, 3, 2, 'vertical="center" wrapText="1"'),
    "note": (3, 0, 0, 'vertical="center"'),
}


@dataclass(slots=True)
class _Styles:
    """用到的樣式：（種類, 數字格式）→ 編號。"""

    palette: Palette
    used: dict[tuple[str, str], int] = field(default_factory=dict)

    def use(self, kind: str, code: str) -> int:
        # 0 是 Excel 沒有指定樣式的格子用的
        return self.used.setdefault((kind, code), len(self.used) + 1)

    def xml(self) -> str:
        codes = {code: at for at, code in enumerate(sorted({c for _, c in self.used}), 164)}
        codes["General"] = 0
        formats = "".join(
            f'<numFmt numFmtId="{at}" formatCode={quoteattr(code)}/>'
            for code, at in codes.items()
            if at
        )
        cells = "".join(
            f'<xf numFmtId="{codes[code]}" fontId="{font}" fillId="{fill}" borderId="{border}" '
            'xfId="0" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" '
            f'applyAlignment="1"><alignment {alignment}/></xf>'
            for kind, code in self.used
            for font, fill, border, alignment in (_KINDS[kind],)
        )
        count = f'<numFmts count="{len(codes) - 1}">{formats}</numFmts>' if formats else ""
        return (
            f"<styleSheet {_NAMESPACES}>{count}{_look(self.palette)}"
            f'<cellXfs count="{len(self.used) + 1}"><xf xfId="0"/>{cells}</cellXfs>'
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            "</styleSheet>"
        )


def _font(color: str, bold: bool = False) -> str:
    return (
        f'<font>{"<b/>" if bold else ""}<sz val="12"/><color rgb="FF{color}"/>'
        '<name val="Microsoft JhengHei"/></font>'
    )


def _fill(color: str) -> str:
    return f'<fill><patternFill patternType="solid"><fgColor rgb="FF{color}"/></patternFill></fill>'


def _border(top: str = "") -> str:
    line = '<{0} style="thin"><color rgb="FFD5DEE6"/></{0}>'
    sides = "".join(line.format(side) for side in ("left", "right"))
    above = f'<top style="medium"><color rgb="FF{top}"/></top>' if top else line.format("top")
    return f"<border>{sides}{above}{line.format('bottom')}</border>"


def _look(palette: Palette) -> str:
    """字型、底色、框線；順序是 `_KINDS` 用的編號。"""
    white, main = palette.background, palette.main
    return (
        f'<fonts count="4">{_font(palette.text)}{_font(white, True)}{_font(main, True)}'
        f"{_font(palette.mute)}</fonts>"
        '<fills count="4"><fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        f'{_fill(main)}{_fill(palette.soft)}</fills><borders count="3"><border/>'
        f'{_border()}{_border(main)}</borders><cellStyleXfs count="1"><xf/></cellStyleXfs>'
    )


_NAMESPACES = (
    f'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="{OFFICE}"'
)


def _relations(items: list[tuple[str, str, str]]) -> str:
    links = "".join(
        f'<Relationship Id="{key}" Type="{OFFICE}/{kind}" Target="{target}"/>'
        for key, kind, target in items
    )
    return f'<Relationships xmlns="{PACKAGE}/relationships">{links}</Relationships>'


def _content_types(sheets: int, drawings: list[int]) -> str:
    kinds = [("workbook", "spreadsheetml.sheet.main"), ("styles", "spreadsheetml.styles")]
    kinds += [(f"worksheets/sheet{at}", "spreadsheetml.worksheet") for at in range(1, sheets + 1)]
    kinds += [(f"drawings/drawing{at}", "drawing") for at in drawings]
    kinds += [(f"charts/chart{at}", "drawingml.chart") for at in drawings]
    return (
        f'<Types xmlns="{PACKAGE}/content-types"><Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(
            f'<Override PartName="/xl/{name}.xml" ContentType="application/vnd.'
            f'openxmlformats-officedocument.{kind}+xml"/>'
            for name, kind in kinds
        )
        + "</Types>"
    )
