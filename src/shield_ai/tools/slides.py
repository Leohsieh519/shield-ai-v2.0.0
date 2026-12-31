"""Markdown 轉成 PowerPoint 檔（#711，docs/12-attachments-and-media.md §4）。

`#` 是封面與章節頁，每個 `##` 是一張投影片。顏色、字型寫在佈景主題，色條、頁尾、頁碼寫在版面配置，
使用者拿到後可以在 PowerPoint 整份換掉。座標與長度的單位都是 pt，一頁 960 × 540。

字的寬度與行高自己估算：放不下時先縮小，再放不下就分到下一張，不會超出頁面。
"""

import math
import re
from dataclasses import dataclass, field
from typing import NamedTuple
from xml.sax.saxutils import escape, quoteattr

from shield_ai.tools.office import (
    DIVIDER,
    INLINE,
    INVALID,
    OFFICE,
    PACKAGE,
    link_target,
    package,
    plain,
    table_cells,
)

MAX_SLIDES = 200
MAX_COLUMNS = 12
MAX_TITLE = 60
"""標題最多幾個全形字；再長就算縮小也放不下兩行。"""


class Palette(NamedTuple):
    text: str
    background: str
    dark: str
    """封面與章節頁的底色。"""
    soft: str
    main: str
    accent: str
    mute: str


PALETTES = {
    "ocean": Palette("24323D", "FFFFFF", "0B2545", "EAF2F5", "13315C", "14807F", "5F707D"),
    "forest": Palette("26332D", "FFFFFF", "17352B", "EBF2EC", "1F4D3D", "A8761A", "5F7067"),
    "warm": Palette("3B2A25", "FFFBF5", "4A1D1F", "F8EBDD", "7A2E2E", "C2601A", "7D665D"),
    "grape": Palette("2E2838", "FFFFFF", "2A1A4A", "F1EDF8", "4B2E83", "C2407A", "6E6680"),
}

LEFT, WIDTH = 60, 840
TOP, BOTTOM = 112, 492
"""內容放在這個範圍，上面是標題，下面是頁尾。"""
_SIZES = (24, 22, 20, 18)
_GAP = 12
"""文字和表格之間。"""
_LINE = 1.4
"""行高是字級的幾倍。寫成固定的點數，換了字型也不會把版面撐開。"""

_HEADING = re.compile(r"\s{0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$")
_PALETTE = re.compile(r"\s*\{(\w+)\}$")
_FENCE = re.compile(r"\s*(?:`{3,}|~{3,})")
_RULE = re.compile(r"\s*([-*_])(?:\s*\1){2,}\s*$")
_ITEM = re.compile(r"(\s*)(?:([-*+])|(\d{1,3})[.)])\s+(.*)")
_SENTENCE = re.compile(r".{1,120}(?:[。！？；]|$)|.{1,120}", re.DOTALL)


class _Line(NamedTuple):
    """一段文字。"""

    text: str
    kind: str = "text"
    """`text`、`bullet`、`heading`，或編號清單的數字。"""
    level: int = 0


class _Row(NamedTuple):
    cells: list[str]
    table: int
    """第幾個表格：相鄰的兩個表格要分開。"""
    widths: tuple[float, ...]
    header: list[str]


_Block = _Line | _Row


@dataclass(slots=True)
class _Section:
    level: int
    title: str
    lines: list[str] = field(default_factory=list)


def to_pptx(markdown: str) -> bytes:
    """轉成 .pptx。沒有標題、太長時丟出 `ValueError`，訊息給模型看。"""
    sections = _sections(INVALID.sub("", markdown))
    palette = PALETTES["ocean"]
    if sections and (found := _PALETTE.search(sections[0].title)):
        if found[1] not in PALETTES:
            raise ValueError(f"沒有「{found[1]}」這套配色，可以用 {'、'.join(PALETTES)}")
        palette = PALETTES[found[1]]
        sections[0].title = sections[0].title[: found.start()]
    if not any(section.title for section in sections):
        raise ValueError("簡報至少要有一個標題：# 是封面，每個 ## 是一張投影片")
    slides: list[_Slide] = []
    for section in sections:
        if _width(plain(section.title)) > MAX_TITLE:
            raise ValueError(f"標題「{plain(section.title)[:20]}…」太長，最多 {MAX_TITLE} 個字")
        slides += _slides(section, first=not slides)
        if len(slides) > MAX_SLIDES:
            raise ValueError(f"簡報最多 {MAX_SLIDES} 張，請分成幾份")
    return _presentation(slides, plain(sections[0].title), palette)


def _sections(markdown: str) -> list[_Section]:
    sections: list[_Section] = []
    fenced = False
    for line in markdown.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
            continue
        heading = None if fenced else _HEADING.match(line)
        if heading and len(heading[1]) <= 2:
            sections.append(_Section(len(heading[1]), heading[2]))
        elif line.strip() and (fenced or not _RULE.match(line)):
            if not sections:
                sections.append(_Section(2, ""))
            sections[-1].lines.append(_literal(line) if fenced else line)
    return sections


def _literal(line: str) -> str:
    """程式碼的一行：符號不當成 Markdown，縮排留著。"""
    code = line.lstrip()
    indent = "\u00a0" * len(line[: len(line) - len(code)].expandtabs(4))
    return indent + re.sub(r"([\\`*_{}\[\]()#+\-.!|~<>])", r"\\\1", code)


# ── 排版 ────────────────────────────────────────────────────────────────────


def _slides(section: _Section, *, first: bool) -> list["_Slide"]:
    blocks = _blocks(section.lines)
    if section.level == 1:
        lines = [block for block in blocks if isinstance(block, _Line)]
        if len(lines) == len(blocks) and sum(_height(line, 20, 800) for line in lines) <= 160:
            return [_cover(section.title, lines, first=first)]
        # 說明太長，封面放不下：標題自己一張，內容接在後面
        return [_cover(section.title, [], first=first), *_pages(section.title, blocks)]
    return _pages(section.title, blocks)


def _cover(title: str, lines: list[_Line], *, first: bool) -> "_Slide":
    slide = _Slide(dark=True)
    slide.title(title, _fit(title, (48, 40, 32, 26) if first else (40, 32, 26), 800, 135))
    if lines:
        slide.text(lines, 80, 318, 800, 160, 20, on_dark=True)
    return slide


def _pages(title: str, blocks: list[_Block]) -> list["_Slide"]:
    """內容由上往下排；全部放得下的最大字級，都放不下就用最小的並分頁。"""
    room = BOTTOM - TOP
    size = next((s for s in _SIZES if _total(blocks, s) <= room), _SIZES[-1])
    pages: list[list[_Block]] = [[]]
    for block in blocks:
        if _total([*pages[-1], block], size) > room and pages[-1]:
            pages.append([])
        if _total([block], size) > room:
            raise ValueError(f"「{plain(title)[:20]}」的表格有一列字太多，一頁放不下")
        pages[-1].append(block)
    slides = []
    for number, page in enumerate(pages, 1):
        slide = _Slide()
        shown = f"{title}（{number}/{len(pages)}）" if len(pages) > 1 and title else title
        slide.title(shown, _fit(shown, (30, 26, 22, 18), 820, 62))
        slide.flow(page, size)
        slides.append(slide)
    return slides


def _blocks(lines: list[str]) -> list[_Block]:
    blocks: list[_Block] = []
    tables = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        following = lines[index + 1] if index + 1 < len(lines) else ""
        if "|" in line and DIVIDER.match(following):
            rows = [table_cells(line)]
            index += 2
            while index < len(lines) and "|" in lines[index]:
                rows.append(table_cells(lines[index]))
                index += 1
            blocks += _table(rows, tables)
            tables += 1
            continue
        index += 1
        if heading := _HEADING.match(line):
            blocks.append(_Line(heading[2], "heading"))
        elif item := _ITEM.match(line):
            level = min(len(item[1].expandtabs(4)) // 2, 2)
            blocks += _split(item[4], item[3] or "bullet", level)
        else:
            blocks += _split(line.strip(" \t").removeprefix("> "), "text", 0)
    return blocks


def _split(text: str, kind: str, level: int) -> list[_Line]:
    """很長的一段拆成幾段，才能分到下一張。"""
    if _width(text) <= 200:
        return [_Line(text, kind, level)]
    pieces = _SENTENCE.findall(text)
    return [_Line(pieces[0], kind, level)] + [_Line(piece, "text", level) for piece in pieces[1:]]


def _table(rows: list[list[str]], number: int) -> list[_Row]:
    count = max(len(row) for row in rows)
    if count > MAX_COLUMNS:
        raise ValueError(f"簡報的表格最多 {MAX_COLUMNS} 欄，請拆開或改成 Excel 檔")
    rows = [row + [""] * (count - len(row)) for row in rows]
    # 欄寬照內容分配；很短或很長的欄都有限度，才不會有一欄擠成直的
    wanted = [min(max(_width(plain(row[x])) for row in rows), 24) + 3 for x in range(count)]
    widths = tuple(WIDTH * one / sum(wanted) for one in wanted)
    return [_Row(row, number, widths, rows[0]) for row in rows]


def _width(text: str) -> float:
    """幾個全形字寬。"""
    return sum(1 if ord(letter) > 0x2E7F else 0.58 for letter in text)


def _lines(text: str, size: float, width: float) -> int:
    # 英文字不能從中間斷開，每行多留半個字
    room = max(width / size - 0.5, 1)
    return sum(max(1, math.ceil(_width(part) / room)) for part in plain(text).split("\n"))


def _fit(text: str, sizes: tuple[int, ...], width: float, height: float) -> int:
    return next((s for s in sizes if _lines(text, s, width) * s * _LINE <= height), sizes[-1])


def _indent(line: _Line, size: float) -> float:
    if line.kind in ("text", "heading"):
        return size * (line.level + 1.2) if line.level else 0
    return size * (line.level + (1.2 if line.kind == "bullet" else 1.6))


def _height(block: _Block, size: float, width: float = WIDTH) -> float:
    if isinstance(block, _Row):
        small = _table_size(size)
        lines = max(
            _lines(cell, small, room - 24)
            for cell, room in zip(block.cells, block.widths, strict=True)
        )
        return lines * small * _LINE + 14
    return _lines(block.text, size, width - _indent(block, size)) * size * _LINE + size * 0.5


def _table_size(size: float) -> float:
    return size - 4


def _total(blocks: list[_Block], size: float) -> float:
    """這些內容排在同一頁的高度；接續的表格要再放一次欄名。"""
    total = 0.0
    before: _Block | None = None
    for block in blocks:
        total += _height(block, size)
        if before is None or not _together(before, block):
            total += _GAP if before else 0
            if isinstance(block, _Row) and block.cells is not block.header:
                total += _height(block._replace(cells=block.header), size)
        before = block
    return total


# ── 投影片 ──────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class _Slide:
    dark: bool = False
    shapes: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)

    def title(self, text: str, size: int) -> None:
        body = self._paragraph(_Line(text), size, "bg1" if self.dark else "accent1", bold=True)
        # 位置照版面配置；標示成標題，大綱模式與螢幕閱讀器才認得
        self.shapes.append(
            f'<p:sp><p:nvSpPr><p:cNvPr id="{self.new_id()}" name="標題"/><p:cNvSpPr/>'
            '<p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr><p:spPr/>'
            f"<p:txBody><a:bodyPr/>{body}</p:txBody></p:sp>"
        )

    def text(
        self,
        lines: list[_Line],
        x: float,
        y: float,
        width: float,
        height: float,
        size: float,
        *,
        on_dark: bool = False,
    ) -> None:
        color = "bg2" if on_dark else "tx1"
        body = "".join(
            self._paragraph(
                line, size, "accent1" if line.kind == "heading" else color, line.kind == "heading"
            )
            for line in lines
        )
        self.shapes.append(
            f'<p:sp><p:nvSpPr><p:cNvPr id="{self.new_id()}" name="文字"/><p:cNvSpPr txBox="1"/>'
            f"<p:nvPr/></p:nvSpPr><p:spPr>{_place(x, y, width, height)}{_RECTANGLE}</p:spPr>"
            f'<p:txBody><a:bodyPr wrap="square" {_NO_INSET}/>{body}</p:txBody></p:sp>'
        )

    def flow(self, blocks: list[_Block], size: float) -> None:
        """由上往下排：相鄰的文字放同一個文字方塊，同一個表格的列放同一個表格。"""
        y: float = TOP
        start = 0
        for end in range(1, len(blocks) + 1):
            if end < len(blocks) and _together(blocks[start], blocks[end]):
                continue
            group = blocks[start:end]
            height = _total(group, size)
            lines = [block for block in group if isinstance(block, _Line)]
            rows = [block for block in group if isinstance(block, _Row)]
            if lines:
                self.text(lines, LEFT, y, WIDTH, height, size)
            else:
                self.table(rows, y, size)
            y += height + _GAP
            start = end

    def table(self, rows: list[_Row], y: float, size: float) -> None:
        first = rows[0]
        if first.cells is not first.header:
            rows = [first._replace(cells=first.header), *rows]
        numeric = [
            all(_NUMERIC.fullmatch(plain(row.cells[x])) for row in rows[1:]) and len(rows) > 1
            for x in range(len(first.widths))
        ]
        small = _table_size(size)
        body = ""
        for at, row in enumerate(rows):
            cells = ""
            for x, cell in enumerate(row.cells):
                color = "bg1" if at == 0 else "tx1"
                shown = self._paragraph(
                    _Line(cell), small, color, bold=at == 0, right=numeric[x], tight=True
                )
                fill = "accent1" if at == 0 else "bg1" if at % 2 else "bg2"
                cells += (
                    f"<a:tc><a:txBody><a:bodyPr/>{shown}</a:txBody>"
                    f'<a:tcPr marL="{_emu(12)}" marR="{_emu(12)}" marT="{_emu(6)}" '
                    f'marB="{_emu(6)}" anchor="ctr">{_fill(fill)}</a:tcPr></a:tc>'
                )
            body += f'<a:tr h="{_emu(_height(row, size))}">{cells}</a:tr>'
        grid = "".join(f'<a:gridCol w="{_emu(width)}"/>' for width in first.widths)
        height = sum(_height(row, size) for row in rows)
        self.shapes.append(
            f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{self.new_id()}" name="表格"/>'
            "<p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>"
            f"{_place(LEFT, y, WIDTH, height, 'p')}<a:graphic>"
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
            f'<a:tbl><a:tblPr firstRow="1" bandRow="1"/><a:tblGrid>{grid}</a:tblGrid>{body}</a:tbl>'
            "</a:graphicData></a:graphic></p:graphicFrame>"
        )

    def new_id(self) -> int:
        return len(self.shapes) + 2  # 1 是整張投影片的群組

    def _paragraph(
        self,
        line: _Line,
        size: float,
        color: str,
        bold: bool = False,
        *,
        right: bool = False,
        tight: bool = False,
    ) -> str:
        after = 0 if tight else size * 0.5
        indent = _emu(_indent(line, size))
        hanging = 0
        marker = "<a:buNone/>"
        number = ""
        style = _Style(size, color, bold)
        if line.kind == "bullet":
            hanging = _emu(size * 1.2)
            marker = f'<a:buClr>{_color("accent2")}</a:buClr><a:buFont typeface="Arial"/>'
            marker += '<a:buChar char="•"/>'
        elif line.kind.isdigit():
            # 不用自動編號：手機預覽不理會從幾開始，分到下一張時會從 1 重來
            hanging = _emu(size * 1.6)
            marker += f'<a:tabLst><a:tab pos="{indent}" algn="l"/></a:tabLst>'
            number = _run(f"{line.kind}.\t", style._replace(color="accent2", bold=True))
        return (
            f'<a:p><a:pPr marL="{indent}" indent="{-hanging}" algn="{"r" if right else "l"}">'
            f'<a:lnSpc><a:spcPts val="{round(size * _LINE * 100)}"/></a:lnSpc>'
            '<a:spcBef><a:spcPts val="0"/></a:spcBef>'
            f'<a:spcAft><a:spcPts val="{round(after * 100)}"/></a:spcAft>{marker}</a:pPr>'
            f"{number}{self._runs(line.text, style)}{style.xml('endParaRPr')}</a:p>"
        )

    def _runs(self, text: str, style: "_Style") -> str:
        parts: list[str] = []
        at = 0
        for found in INLINE.finditer(text):
            parts.append(_run(text[at : found.start()], style))
            at = found.end()
            kind = found.lastgroup or ""
            if kind == "br":
                parts.append(f"<a:br>{style.xml('rPr')}</a:br>")
            elif kind in ("url", "target"):
                label = plain(found["label"]) if kind == "target" else found[kind]
                if url := link_target(found[kind]):
                    self.links.append(url)
                    parts.append(_run(label, style._replace(link=f"link{len(self.links)}")))
                else:
                    parts.append(_run(label, style))
            elif kind in ("escaped", "code"):
                parts.append(_run(found[kind], style))
            else:
                parts.append(
                    self._runs(
                        found[kind],
                        style._replace(
                            bold=style.bold or kind in ("bold", "bold2", "both"),
                            italic=style.italic or kind in ("italic", "italic2", "both"),
                            strike=style.strike or kind == "strike",
                        ),
                    )
                )
        parts.append(_run(text[at:], style))
        return "".join(parts)

    def xml(self) -> str:
        return (
            f"<p:sld {_NAMESPACES}><p:cSld><p:spTree>{_GROUP}{''.join(self.shapes)}</p:spTree>"
            "</p:cSld><p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>"
        )


_NUMERIC = re.compile(r"[-+]?(?:NT\$|US\$|[$€£¥])?[\d,]+(?:\.\d+)?\s?[%元]?|[-–—]?")


def _together(first: _Block, second: _Block) -> bool:
    if isinstance(first, _Row) and isinstance(second, _Row):
        return first.table == second.table
    return isinstance(first, _Line) and isinstance(second, _Line)


class _Style(NamedTuple):
    size: float
    color: str
    bold: bool = False
    italic: bool = False
    strike: bool = False
    link: str = ""

    def xml(self, tag: str) -> str:
        flags = (' b="1"' if self.bold else "") + (' i="1"' if self.italic else "")
        flags += ' strike="sngStrike"' if self.strike else ""
        link = f'<a:hlinkClick r:id="{self.link}"/>' if self.link else ""
        return (
            f'<a:{tag} lang="zh-TW" sz="{round(self.size * 100)}"{flags}>{_fill(self.color)}'
            f'<a:latin typeface="+mn-lt"/><a:ea typeface="+mn-ea"/>{link}</a:{tag}>'
        )


def _run(text: str, style: _Style) -> str:
    return f"<a:r>{style.xml('rPr')}<a:t>{escape(text)}</a:t></a:r>" if text else ""


def _emu(points: float) -> int:
    return round(points * 12_700)


def _color(name: str) -> str:
    return f'<a:schemeClr val="{name}"/>'


def _fill(name: str) -> str:
    return f"<a:solidFill>{_color(name)}</a:solidFill>"


def _place(x: float, y: float, width: float, height: float, space: str = "a") -> str:
    return (
        f'<{space}:xfrm><a:off x="{_emu(x)}" y="{_emu(y)}"/>'
        f'<a:ext cx="{_emu(width)}" cy="{_emu(height)}"/></{space}:xfrm>'
    )


# ── 佈景主題、版面配置、打包 ─────────────────────────────────────────────────

_NAMESPACES = (
    f'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="{OFFICE}" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
)
_GROUP = '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
_NO_INSET = 'lIns="0" tIns="0" rIns="0" bIns="0"'
_RECTANGLE = '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'


def _presentation(slides: list[_Slide], name: str, palette: Palette) -> bytes:
    numbered = range(1, len(slides) + 1)
    parts = {
        "[Content_Types].xml": _content_types(len(slides)),
        "_rels/.rels": _relations([("deck", "officeDocument", "ppt/presentation.xml")]),
        "ppt/presentation.xml": f"<p:presentation {_NAMESPACES}><p:sldMasterIdLst>"
        '<p:sldMasterId id="2147483648" r:id="master"/></p:sldMasterIdLst><p:sldIdLst>'
        + "".join(f'<p:sldId id="{255 + at}" r:id="slide{at}"/>' for at in numbered)
        + f'</p:sldIdLst><p:sldSz cx="{_emu(960)}" cy="{_emu(540)}"/>'
        '<p:notesSz cx="6858000" cy="9144000"/></p:presentation>',
        "ppt/_rels/presentation.xml.rels": _relations(
            [("master", "slideMaster", "slideMasters/slideMaster1.xml")]
            + [("theme", "theme", "theme/theme1.xml")]
            + [(f"slide{at}", "slide", f"slides/slide{at}.xml") for at in numbered]
        ),
        "ppt/theme/theme1.xml": _theme(palette),
        "ppt/slideMasters/slideMaster1.xml": _MASTER,
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": _relations(
            [
                (f"layout{at}", "slideLayout", f"../slideLayouts/slideLayout{at}.xml")
                for at in (1, 2)
            ]
            + [("theme", "theme", "../theme/theme1.xml")]
        ),
        "ppt/slideLayouts/slideLayout1.xml": _layout("封面與章節", "tx2", _DARK),
        "ppt/slideLayouts/slideLayout2.xml": _layout("內容", "bg1", _LIGHT + _footer(name)),
    }
    for at in (1, 2):
        parts[f"ppt/slideLayouts/_rels/slideLayout{at}.xml.rels"] = _relations(
            [("master", "slideMaster", "../slideMasters/slideMaster1.xml")]
        )
    for at, slide in enumerate(slides, 1):
        if not slide.dark:
            slide.shapes.append(_page_number(slide.new_id(), str(at)))
        layout = f"../slideLayouts/slideLayout{1 if slide.dark else 2}.xml"
        parts[f"ppt/slides/slide{at}.xml"] = slide.xml()
        parts[f"ppt/slides/_rels/slide{at}.xml.rels"] = _relations(
            [("layout", "slideLayout", layout)], slide.links
        )
    return package(parts)


def _shape(at: int, x: float, y: float, width: float, height: float, color: str) -> str:
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{at}" name="裝飾 {at}"/><p:cNvSpPr/><p:nvPr userDrawn="1"/>'
        f"</p:nvSpPr><p:spPr>{_place(x, y, width, height)}{_RECTANGLE}{_fill(color)}"
        "<a:ln><a:noFill/></a:ln></p:spPr>"
        "<p:txBody><a:bodyPr/><a:p><a:endParaRPr/></a:p></p:txBody></p:sp>"
    )


def _title(x: float, y: float, width: float, height: float, anchor: str) -> str:
    return (
        '<p:sp><p:nvSpPr><p:cNvPr id="2" name="標題"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
        f'<p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr><p:spPr>{_place(x, y, width, height)}'
        f"{_RECTANGLE}</p:spPr><p:txBody><a:bodyPr {_NO_INSET} "
        f'anchor="{anchor}"><a:normAutofit/></a:bodyPr><a:p><a:r><a:rPr lang="zh-TW"/>'
        "<a:t>標題</a:t></a:r></a:p></p:txBody></p:sp>"
    )


def _footer(name: str) -> str:
    """頁尾的簡報名稱，和頁碼的位置。"""
    shown = _run(name if _width(name) <= 40 else name[:40] + "…", _Style(11, "accent3"))
    return (
        '<p:sp><p:nvSpPr><p:cNvPr id="8" name="簡報名稱"/><p:cNvSpPr txBox="1"/>'
        f'<p:nvPr userDrawn="1"/></p:nvSpPr><p:spPr>{_place(LEFT, 506, 600, 20)}{_RECTANGLE}'
        f'</p:spPr><p:txBody><a:bodyPr wrap="square" {_NO_INSET}/><a:p>{shown}</a:p></p:txBody>'
        f"</p:sp>{_page_number(9, '‹#›', _place(820, 506, 80, 20) + _RECTANGLE)}"
    )


def _page_number(at: int, text: str, place: str = "") -> str:
    """頁碼是欄位，使用者增刪投影片後會自己更新；文字是預覽用的。"""
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{at}" name="頁碼"/><p:cNvSpPr/><p:nvPr>'
        f'<p:ph type="sldNum" sz="quarter" idx="12"/></p:nvPr></p:nvSpPr><p:spPr>{place}</p:spPr>'
        f'<p:txBody><a:bodyPr {_NO_INSET}/><a:p><a:pPr algn="r"/>'
        '<a:fld id="{B6F15528-21DE-4FAA-801E-634DDDAF4B2B}" type="slidenum">'
        f"{_Style(11, 'accent3').xml('rPr')}<a:t>{text}</a:t></a:fld></a:p></p:txBody></p:sp>"
    )


_DARK = (
    _shape(3, 0, 0, 18, 540, "accent2")
    + _shape(4, 80, 298, 70, 5, "accent2")
    + _title(80, 145, 800, 138, "b")
)
_LIGHT = _shape(3, 60, 38, 8, 46, "accent2") + _title(82, 28, 818, 66, "ctr")


def _layout(name: str, background: str, shapes: str) -> str:
    return (
        f'<p:sldLayout {_NAMESPACES} preserve="1" userDrawn="1"><p:cSld name={quoteattr(name)}>'
        f"<p:bg><p:bgPr>{_fill(background)}<a:effectLst/></p:bgPr></p:bg>"
        f"<p:spTree>{_GROUP}{shapes}</p:spTree></p:cSld>"
        "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sldLayout>"
    )


_MASTER = (
    f"<p:sldMaster {_NAMESPACES}><p:cSld><p:bg><p:bgPr>{_fill('bg1')}<a:effectLst/></p:bgPr>"
    f"</p:bg><p:spTree>{_GROUP}{_title(82, 28, 818, 66, 'ctr')}</p:spTree></p:cSld>"
    '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" '
    'accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" '
    'folHlink="folHlink"/><p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="layout1"/>'
    '<p:sldLayoutId id="2147483650" r:id="layout2"/></p:sldLayoutIdLst><p:txStyles><p:titleStyle>'
    f'<a:lvl1pPr><a:defRPr sz="3000" b="1">{_fill("accent1")}<a:latin typeface="+mj-lt"/>'
    '<a:ea typeface="+mj-ea"/></a:defRPr></a:lvl1pPr></p:titleStyle><p:bodyStyle/><p:otherStyle/>'
    "</p:txStyles></p:sldMaster>"
)


def _theme(palette: Palette) -> str:
    colors = {
        "dk1": palette.text,
        "lt1": palette.background,
        "dk2": palette.dark,
        "lt2": palette.soft,
        "accent1": palette.main,
        "accent2": palette.accent,
        "accent3": palette.mute,
        "accent4": palette.dark,
        "accent5": palette.text,
        "accent6": palette.soft,
        "hlink": palette.accent,
        "folHlink": palette.mute,
    }
    scheme = "".join(f'<a:{k}><a:srgbClr val="{v}"/></a:{k}>' for k, v in colors.items())
    font = '<a:latin typeface="Microsoft JhengHei"/><a:ea typeface="Microsoft JhengHei"/>'
    font += '<a:cs typeface=""/>'
    fill = _fill("phClr") * 3
    return (
        '<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="輝盾">'
        f'<a:themeElements><a:clrScheme name="輝盾">{scheme}</a:clrScheme>'
        f'<a:fontScheme name="輝盾"><a:majorFont>{font}</a:majorFont><a:minorFont>{font}'
        f'</a:minorFont></a:fontScheme><a:fmtScheme name="輝盾"><a:fillStyleLst>{fill}'
        f"</a:fillStyleLst><a:lnStyleLst>{f'<a:ln>{_fill("phClr")}</a:ln>' * 3}</a:lnStyleLst>"
        f"<a:effectStyleLst>{'<a:effectStyle><a:effectLst/></a:effectStyle>' * 3}"
        f"</a:effectStyleLst><a:bgFillStyleLst>{fill}</a:bgFillStyleLst></a:fmtScheme>"
        "</a:themeElements></a:theme>"
    )


def _relations(items: list[tuple[str, str, str]], urls: list[str] | None = None) -> str:
    links = "".join(
        f'<Relationship Id="{key}" Type="{OFFICE}/{kind}" Target="{target}"/>'
        for key, kind, target in items
    )
    links += "".join(
        f'<Relationship Id="link{at}" Type="{OFFICE}/hyperlink" Target={quoteattr(url)} '
        'TargetMode="External"/>'
        for at, url in enumerate(urls or [], 1)
    )
    return f'<Relationships xmlns="{PACKAGE}/relationships">{links}</Relationships>'


def _content_types(slides: int) -> str:
    kinds = [
        ("presentation.xml", "presentationml.presentation.main"),
        ("theme/theme1.xml", "theme"),
        ("slideMasters/slideMaster1.xml", "presentationml.slideMaster"),
        ("slideLayouts/slideLayout1.xml", "presentationml.slideLayout"),
        ("slideLayouts/slideLayout2.xml", "presentationml.slideLayout"),
    ]
    kinds += [(f"slides/slide{at}.xml", "presentationml.slide") for at in range(1, slides + 1)]
    return (
        f'<Types xmlns="{PACKAGE}/content-types"><Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(
            f'<Override PartName="/ppt/{name}" ContentType="application/vnd.'
            f'openxmlformats-officedocument.{kind}+xml"/>'
            for name, kind in kinds
        )
        + "</Types>"
    )
