"""畫出投影片並存成 PowerPoint 檔（#711）。內容怎麼排由 `slides.py` 決定。

顏色、字型寫在佈景主題，色條、頁尾、頁碼寫在版面配置，使用者拿到後可以在 PowerPoint 整份換掉。
座標與長度的單位都是 pt，一頁 960 × 540。
"""

import math
import re
from dataclasses import dataclass, field
from typing import NamedTuple
from xml.sax.saxutils import escape, quoteattr

from shield_ai.tools.charts import chart_frame
from shield_ai.tools.office import INLINE, OFFICE, PACKAGE, link_target, package, plain
from shield_ai.tools.palette import Palette

LEFT, WIDTH = 60, 840
TOP, BOTTOM = 112, 492
"""內容放在這個範圍，上面是標題，下面是頁尾。"""
GAP = 12
"""文字和表格之間。"""
LINE = 1.4
"""行高是字級的幾倍。寫成固定的點數，換了字型也不會把版面撐開。"""


class Line(NamedTuple):
    """一段文字。"""

    text: str
    kind: str = "text"
    """`text`、`bullet`、`heading`，或編號清單的數字。"""
    level: int = 0


class Row(NamedTuple):
    cells: list[str]
    table: int
    """第幾個表格：相鄰的兩個表格要分開。"""
    widths: tuple[float, ...]
    header: list[str]


Block = Line | Row


class Paragraph(NamedTuple):
    line: Line
    size: float
    color: str = "tx1"
    bold: bool = False
    align: str = "l"
    tight: bool = False
    """後面不留空白：方塊裡只有一行、要垂直置中時用。"""


class Body(NamedTuple):
    """一個文字方塊的內容與外觀。"""

    paragraphs: list[Paragraph]
    fill: str = ""
    shape: str = "rect"
    inset: float = 0
    anchor: str = "t"


class Drawn(NamedTuple):
    """一張圖表。"""

    xml: str
    workbook: bytes
    description: str
    """替代文字，螢幕閱讀器會唸。"""


def plain_text(lines: list[Line], size: float, color: str = "tx1") -> list[Paragraph]:
    """一般的內文；小標題用主色粗體。"""
    return [
        Paragraph(line, size, "accent1", True)
        if line.kind == "heading"
        else Paragraph(line, size, color)
        for line in lines
    ]


def text_width(text: str) -> float:
    """幾個全形字寬。"""
    return sum(1 if ord(letter) > 0x2E7F else 0.58 for letter in text)


def line_count(text: str, size: float, width: float) -> int:
    # 英文字不能從中間斷開，每行多留半個字
    room = max(width / size - 0.5, 1)
    return sum(max(1, math.ceil(text_width(part) / room)) for part in plain(text).split("\n"))


def fit(text: str, sizes: tuple[int, ...], width: float, height: float) -> int:
    return next((s for s in sizes if line_count(text, s, width) * s * LINE <= height), sizes[-1])


def _indent(line: Line, size: float) -> float:
    if line.kind in ("text", "heading"):
        return size * (line.level + 1.2) if line.level else 0
    return size * (line.level + (1.2 if line.kind == "bullet" else 1.6))


def height_of(block: Block, size: float, width: float = WIDTH) -> float:
    if isinstance(block, Row):
        small = _table_size(size)
        lines = max(
            line_count(cell, small, room - 24)
            for cell, room in zip(block.cells, block.widths, strict=True)
        )
        return lines * small * LINE + 14
    return line_count(block.text, size, width - _indent(block, size)) * size * LINE + size * 0.5


def _table_size(size: float) -> float:
    return size - 4


def total_height(blocks: list[Block], size: float, width: float = WIDTH) -> float:
    """這些內容排在同一頁的高度；接續的表格要再放一次欄名。"""
    total = 0.0
    before: Block | None = None
    for block in blocks:
        total += height_of(block, size, width)
        if before is None or not together(before, block):
            total += GAP if before else 0
            if isinstance(block, Row) and block.cells is not block.header:
                total += height_of(block._replace(cells=block.header), size)
        before = block
    return total


# ── 投影片 ──────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Slide:
    dark: bool = False
    shapes: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    charts: list[tuple[str, bytes]] = field(default_factory=list)
    """圖表的 XML 與內嵌的 Excel 檔。"""

    def title(self, text: str, size: int) -> None:
        body = self._paragraph(Line(text), size, "bg1" if self.dark else "accent1", bold=True)
        # 位置照版面配置；標示成標題，大綱模式與螢幕閱讀器才認得
        self.shapes.append(
            f'<p:sp><p:nvSpPr><p:cNvPr id="{self.new_id()}" name="標題"/><p:cNvSpPr/>'
            '<p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr><p:spPr/>'
            f"<p:txBody><a:bodyPr/>{body}</p:txBody></p:sp>"
        )

    def text(self, x: float, y: float, width: float, height: float, body: Body) -> None:
        """文字方塊；`body.fill` 有值時是有底色的方塊。"""
        paragraphs = "".join(
            self._paragraph(one.line, one.size, one.color, one.bold, one.align, tight=one.tight)
            for one in body.paragraphs
        )
        inset = " ".join(f'{side}Ins="{_emu(body.inset)}"' for side in "ltrb")
        looks = _fill(body.fill) if body.fill else ""
        kind = "" if body.fill else ' txBox="1"'  # 標成文字方塊時，預覽會把圓形畫成方形
        self.shapes.append(
            f'<p:sp><p:nvSpPr><p:cNvPr id="{self.new_id()}" name="文字"/><p:cNvSpPr{kind}/>'
            f"<p:nvPr/></p:nvSpPr><p:spPr>{_place(x, y, width, height)}{_SHAPES[body.shape]}{looks}"
            f'</p:spPr><p:txBody><a:bodyPr wrap="square" {inset} anchor="{body.anchor}"/>'
            f"{paragraphs}</p:txBody></p:sp>"
        )

    def bar(self, x: float, y: float, width: float, height: float) -> None:
        """強調色的色條。"""
        self.shapes.append(_shape(self.new_id(), x, y, width, height, "accent2"))

    def chart(self, x: float, y: float, width: float, height: float, made: "Drawn") -> None:
        self.charts.append((made.xml, made.workbook))
        self.shapes.append(
            f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{self.new_id()}" name="圖表" '
            f"descr={quoteattr(made.description)}/><p:cNvGraphicFramePr/><p:nvPr/>"
            f"</p:nvGraphicFramePr>{_place(x, y, width, height, 'p')}"
            f"{chart_frame(f'chart{len(self.charts)}')}</p:graphicFrame>"
        )

    def flow(self, blocks: list[Block], size: float) -> None:
        """由上往下排：相鄰的文字放同一個文字方塊，同一個表格的列放同一個表格。"""
        y: float = TOP
        start = 0
        for end in range(1, len(blocks) + 1):
            if end < len(blocks) and together(blocks[start], blocks[end]):
                continue
            group = blocks[start:end]
            height = total_height(group, size)
            lines = [block for block in group if isinstance(block, Line)]
            rows = [block for block in group if isinstance(block, Row)]
            if lines:
                self.text(LEFT, y, WIDTH, height, Body(plain_text(lines, size)))
            else:
                self.table(rows, y, size)
            y += height + GAP
            start = end

    def table(self, rows: list[Row], y: float, size: float) -> None:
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
                    Line(cell),
                    small,
                    color,
                    bold=at == 0,
                    align="r" if numeric[x] else "l",
                    tight=True,
                )
                fill = "accent1" if at == 0 else "bg1" if at % 2 else "bg2"
                cells += (
                    f"<a:tc><a:txBody><a:bodyPr/>{shown}</a:txBody>"
                    f'<a:tcPr marL="{_emu(12)}" marR="{_emu(12)}" marT="{_emu(6)}" '
                    f'marB="{_emu(6)}" anchor="ctr">{_fill(fill)}</a:tcPr></a:tc>'
                )
            body += f'<a:tr h="{_emu(height_of(row, size))}">{cells}</a:tr>'
        grid = "".join(f'<a:gridCol w="{_emu(width)}"/>' for width in first.widths)
        height = sum(height_of(row, size) for row in rows)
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
        line: Line,
        size: float,
        color: str,
        bold: bool = False,
        align: str = "l",
        *,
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
            number = _run(f"{line.kind}.\t", style._replace(color="accent1", bold=True))
        return (
            f'<a:p><a:pPr marL="{indent}" indent="{-hanging}" algn="{align}">'
            f'<a:lnSpc><a:spcPts val="{round(size * LINE * 100)}"/></a:lnSpc>'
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


def together(first: Block, second: Block) -> bool:
    if isinstance(first, Row) and isinstance(second, Row):
        return first.table == second.table
    return isinstance(first, Line) and isinstance(second, Line)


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
_SHAPES = {
    "rect": _RECTANGLE,
    "ellipse": '<a:prstGeom prst="ellipse"><a:avLst/></a:prstGeom>',
    "roundRect": '<a:prstGeom prst="roundRect"><a:avLst><a:gd name="adj" fmla="val 6000"/>'
    "</a:avLst></a:prstGeom>",
}


def save(slides: list[Slide], name: str, palette: Palette) -> bytes:
    numbered = range(1, len(slides) + 1)
    parts: dict[str, str | bytes] = {
        "[Content_Types].xml": _content_types(
            len(slides), sum(len(slide.charts) for slide in slides)
        ),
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
    charts = 0
    for at, slide in enumerate(slides, 1):
        if not slide.dark:
            slide.shapes.append(_page_number(slide.new_id(), str(at)))
        layout = f"../slideLayouts/slideLayout{1 if slide.dark else 2}.xml"
        parts[f"ppt/slides/slide{at}.xml"] = slide.xml()
        related = [("layout", "slideLayout", layout)]
        for n, (xml, workbook) in enumerate(slide.charts, 1):
            charts += 1
            related.append((f"chart{n}", "chart", f"../charts/chart{charts}.xml"))
            parts[f"ppt/charts/chart{charts}.xml"] = xml
            parts[f"ppt/charts/_rels/chart{charts}.xml.rels"] = _relations(
                [("book", "package", f"../embeddings/data{charts}.xlsx")]
            )
            parts[f"ppt/embeddings/data{charts}.xlsx"] = workbook
        parts[f"ppt/slides/_rels/slide{at}.xml.rels"] = _relations(related, slide.links)
    return package(parts)


def _shape(at: int, x: float, y: float, width: float, height: float, color: str) -> str:
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{at}" name="裝飾 {at}"/><p:cNvSpPr/><p:nvPr/>'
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
    shown = _run(name if text_width(name) <= 40 else name[:40] + "…", _Style(11, "accent3"))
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
        "accent4": palette.on_accent,
        "accent5": palette.text,
        "accent6": palette.soft,
        "hlink": palette.main,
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


def _content_types(slides: int, charts: int) -> str:
    kinds = [
        ("presentation.xml", "presentationml.presentation.main"),
        ("theme/theme1.xml", "theme"),
        ("slideMasters/slideMaster1.xml", "presentationml.slideMaster"),
        ("slideLayouts/slideLayout1.xml", "presentationml.slideLayout"),
        ("slideLayouts/slideLayout2.xml", "presentationml.slideLayout"),
    ]
    kinds += [(f"slides/slide{at}.xml", "presentationml.slide") for at in range(1, slides + 1)]
    kinds += [(f"charts/chart{at}.xml", "drawingml.chart") for at in range(1, charts + 1)]
    return (
        f'<Types xmlns="{PACKAGE}/content-types"><Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/><Default Extension="xlsx" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"/>'
        + "".join(
            f'<Override PartName="/ppt/{name}" ContentType="application/vnd.'
            f'openxmlformats-officedocument.{kind}+xml"/>'
            for name, kind in kinds
        )
        + "</Types>"
    )
