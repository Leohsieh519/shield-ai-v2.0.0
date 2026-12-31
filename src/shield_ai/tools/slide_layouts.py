"""簡報的版面：卡片、步驟、大數字、左右比較（#711）。

寫在標題後面，例如 `## 颱風的四個階段 {steps}`；沒有寫時依內容判斷。內容放不進去就改用條列，
並把原因告訴模型，讓它改。
"""

import re
from collections.abc import Callable
from typing import NamedTuple

from shield_ai.tools.charts import Kind, Look, chart_xml
from shield_ai.tools.deck import (
    BOTTOM,
    GAP,
    LEFT,
    LINE,
    TOP,
    WIDTH,
    Block,
    Body,
    Drawn,
    Line,
    Paragraph,
    Row,
    Slide,
    height_of,
    line_count,
    plain_text,
    text_width,
    total_height,
)
from shield_ai.tools.excel import chart_data
from shield_ai.tools.office import Unfit, plain

_BETWEEN = 20
"""方塊之間的距離。"""
_BAR = 14
"""卡片上方的強調色條和文字的距離。"""
_SIZES = ((24, 20), (22, 18), (20, 16))
"""（小標題, 說明）的字級，放得下的最大一組。"""
_BOLD_HEAD = re.compile(r"\*\*(.{1,60}?)\*\*\s*(?:[：:]|[-–—]+\s)?\s*(.*)", re.DOTALL)
_PLAIN_HEAD = re.compile(r"([^：。，]{1,24})(?:：|:\s)\s*(.+)", re.DOTALL)
_FIGURE = re.compile(r"[^\d]{0,4}\d[\d,.]*.{0,6}")


class _Item(NamedTuple):
    head: str
    body: list[Line]


class _Parts(NamedTuple):
    items: list[_Item]
    numbered: bool
    notes: list[Line]
    """清單後面的文字，例如資料來源；放在最下面。"""


def layout(name: str, blocks: list[Block], slide: Slide) -> None:
    """把內容畫在這張投影片；放不進去時丟出 `Unfit`，投影片不變。"""
    if name == "compare":
        _compare(blocks, slide)
        return
    parts = _parts(blocks)
    room = BOTTOM - TOP - _notes_height(parts.notes)
    _DRAW[name](parts.items, slide, room)
    _write_notes(parts.notes, slide)


def _write_notes(notes: list[Line], slide: Slide) -> None:
    if notes:
        height = _notes_height(notes) - GAP
        body = Body([Paragraph(line, _NOTE, "accent3") for line in notes])
        slide.text(LEFT, BOTTOM - height, WIDTH, height, body)


def draw(kind: Kind, columns: list[str], blocks: list[Block], slide: Slide) -> None:
    """把表格畫成圖表；清單放在右邊當重點，其他文字（資料來源）放在最下面。"""
    rows = [block for block in blocks if isinstance(block, Row)]
    lines = [block for block in blocks if isinstance(block, Line)]
    if not rows or any(row.table != rows[0].table for row in rows):
        raise Unfit("要有一個表格，而且只能有一個")
    if any(line.kind == "heading" for line in lines):
        raise Unfit("不能有小標題")
    points = [line for line in lines if line.kind != "text"]
    notes = [line for line in lines if line.kind == "text"]
    room = BOTTOM - TOP - _notes_height(notes)
    if room < _LOWEST:
        raise Unfit("表格以外的文字太多")
    size = next((s for s in (20, 18, 16) if total_height([*points], s, _ASIDE) <= room), 0)
    if not size:
        raise Unfit("右邊的重點太多，請縮短或拆成兩張")
    chart, sheet, workbook = chart_data(kind, columns, [row.cells for row in rows])
    xml = chart_xml(chart, sheet, _LOOK, book="book")
    names = "、".join(series.name for series in chart.series)
    drawn = Drawn(xml, workbook, f"{names}（{'、'.join(chart.labels[:12])}）")
    slide.chart(LEFT, TOP, WIDTH - (_ASIDE + _BETWEEN if points else 0), room, drawn)
    if points:
        body = Body(plain_text(points, size), anchor="ctr")
        slide.text(LEFT + WIDTH - _ASIDE, TOP, _ASIDE, room, body)
    _write_notes(notes, slide)


_ASIDE = 270
_LOWEST = 200
"""圖表至少要這麼高才看得清楚。"""
_LOOK = Look(("accent1", "accent2", "accent3"), "tx1", "bg2", "bg1", 14)


def guess(blocks: list[Block]) -> str:
    """沒有指定版面時，看內容像哪一種；都不像就回傳空字串，用條列。"""
    groups = [block for block in blocks if isinstance(block, Line) and block.kind == "heading"]
    if len(groups) == 2 and blocks[0] is groups[0]:
        return "compare"
    try:
        parts = _parts(blocks)
    except Unfit:
        return ""
    if len(parts.items) < 2 or not all(item.head and item.body for item in parts.items):
        return ""
    if parts.numbered:
        return "steps"
    if all(_FIGURE.fullmatch(plain(item.head)) for item in parts.items):
        return "stats"
    return "cards"


def _parts(blocks: list[Block]) -> _Parts:
    items: list[_Item] = []
    notes: list[Line] = []
    numbered = False
    for block in blocks:
        if not isinstance(block, Line) or block.kind == "heading":
            raise Unfit("只能放一個清單，不能有表格或小標題")
        if block.kind == "text":
            if not items:
                raise Unfit("清單前面不能有文字")
            (items[-1].body if block.level else notes).append(block._replace(level=0))
        elif notes:
            raise Unfit("只能放一個清單")
        elif block.level:
            if not items:
                raise Unfit("清單要從第一層開始")
            items[-1].body.append(Line(block.text))
        else:
            numbered = numbered or block.kind != "bullet"
            items.append(_item(block.text))
    if not items:
        raise Unfit("內容要寫成清單")
    return _Parts(items, numbered, notes)


def _item(text: str) -> _Item:
    """「重點：說明」拆成兩部分。"""
    if found := _BOLD_HEAD.fullmatch(text) or _PLAIN_HEAD.fullmatch(text):
        head, body = found[1].strip(" ：:"), found[2].strip()
        return _Item(head, [Line(body)] if body else [])
    if text_width(plain(text)) <= 16:
        return _Item(text, [])
    return _Item("", [Line(text)])


_NOTE = 14


def _notes_height(notes: list[Line]) -> float:
    return sum(height_of(line, _NOTE) for line in notes) + GAP if notes else 0


def _content(item: _Item, sizes: tuple[int, int], align: str = "l") -> list[Paragraph]:
    head, body = sizes
    title = [Paragraph(Line(item.head), head, "accent1", True, align)] if item.head else []
    return title + [Paragraph(line, body, align=align) for line in item.body]


def _tall(paragraphs: list[Paragraph], width: float) -> float:
    return sum(height_of(one.line, one.size, width) for one in paragraphs)


def _largest(
    items: list[_Item], width: float, room: float, align: str = "l"
) -> tuple[list[list[Paragraph]], float]:
    """每一項的內容與最高那一項的高度；用放得下的最大字級。"""
    for sizes in _SIZES:
        contents = [_content(item, sizes, align) for item in items]
        height = max(_tall(content, width) for content in contents)
        if height <= room:
            return contents, height
    raise Unfit("字太多，每一項請縮短或拆成兩張")


def _count(items: list[_Item], fewest: int, most: int) -> int:
    if not fewest <= len(items) <= most:
        raise Unfit(f"要 {fewest} 到 {most} 項，現在有 {len(items)} 項")
    return len(items)


def _cards(items: list[_Item], slide: Slide, room: float) -> None:
    count = _count(items, 2, 6)
    columns = 2 if count in (2, 4) else 3
    rows = -(-count // columns)
    width = (WIDTH - _BETWEEN * (columns - 1)) / columns
    most = (room - _BETWEEN * (rows - 1)) / rows
    padding = 2 * _INSET + _BAR
    contents, tallest = _largest(items, width - 2 * _INSET, most - padding)
    fewest = 170 if any(item.body for item in items) else 0
    height = min(max(tallest + padding, fewest), most)
    top = TOP + (room - height * rows - _BETWEEN * (rows - 1)) / 3
    for at, content in enumerate(contents):
        x = LEFT + at % columns * (width + _BETWEEN)
        y = top + at // columns * (height + _BETWEEN)
        _card(slide, x, y, width, height, content)


_INSET = 22
_WIDE_INSET = 28
"""有項目符號的方塊：手機預覽會把符號畫得比較左邊。"""


def _card(
    slide: Slide, x: float, y: float, width: float, height: float, content: list[Paragraph]
) -> None:
    """文字和底色是同一個方塊，使用者搬動時會一起走；上面留給色條的空間用一個空段落。"""
    space = Paragraph(Line(""), _BAR / (LINE + 0.5))
    slide.text(x, y, width, height, Body([space, *content], "bg2", "roundRect", _INSET))
    slide.bar(x + _INSET, y + _INSET, 40, 4)


def _steps(items: list[_Item], slide: Slide, room: float) -> None:
    count = _count(items, 2, 5)
    width = WIDTH / count
    contents, height = _largest(items, width - 24, room - 72, "ctr")
    top = TOP + (room - 72 - height) / 3
    slide.bar(LEFT + width / 2, top + 25, WIDTH - width, 3)
    for at, content in enumerate(contents):
        x = LEFT + at * width
        number = Paragraph(Line(str(at + 1)), 20, "bg1", True, "ctr", tight=True)
        circle = Body([number], "accent1", "ellipse", anchor="ctr")
        slide.text(x + width / 2 - 26, top, 52, 52, circle)
        slide.text(x + 12, top + 72, width - 24, height, Body(content))


def _stats(items: list[_Item], slide: Slide, room: float) -> None:
    count = _count(items, 1, 4)
    width = min((WIDTH - _BETWEEN * (count - 1)) / count, 410)
    inner = width - 2 * _INSET
    size = next(
        (s for s in (54, 46, 38, 32) if all(line_count(i.head, s, inner) == 1 for i in items)), 0
    )
    if not size or not all(item.head for item in items):
        raise Unfit("每一項開頭要是很短的數字，例如「26.5°C：需要的海水溫度」")
    for small in (20, 18, 16):
        contents = [
            [
                Paragraph(Line(item.head), size, "accent1", True),
                *(Paragraph(line, small) for line in item.body),
            ]
            for item in items
        ]
        height = max(_tall(content, inner) for content in contents) + 2 * _INSET + _BAR
        if height <= room:
            break
    else:
        raise Unfit("字太多，每一項的說明請縮短")
    height = max(height, 200)
    top = TOP + (room - height) / 3
    left = LEFT + (WIDTH - width * count - _BETWEEN * (count - 1)) / 2
    for at, content in enumerate(contents):
        _card(slide, left + at * (width + _BETWEEN), top, width, height, content)


def _compare(blocks: list[Block], slide: Slide) -> None:
    groups: list[tuple[str, list[Line]]] = []
    for block in blocks:
        if not isinstance(block, Line):
            raise Unfit("不能放表格")
        if block.kind == "heading":
            groups.append((block.text, []))
        elif not groups:
            raise Unfit("每一邊要用 ### 開頭")
        else:
            groups[-1][1].append(block)
    if not 2 <= len(groups) <= 3:
        raise Unfit(f"要有 2 或 3 個 ### 開頭的部分，現在有 {len(groups)} 個")
    width = (WIDTH - _BETWEEN * (len(groups) - 1)) / len(groups)
    if any(line_count(head, 20, width - 24) > 1 for head, _ in groups):
        raise Unfit("### 的標題太長")
    room = BOTTOM - TOP - 48 - 2 * _WIDE_INSET
    for size in (22, 20, 18, 16):
        tallest = max(
            sum(height_of(line, size, width - 2 * _WIDE_INSET) for line in lines)
            for _, lines in groups
        )
        if tallest <= room:
            break
    else:
        raise Unfit("字太多，請縮短或拆成兩張")
    height = max(tallest + 2 * _WIDE_INSET, 150)
    for at, (head, lines) in enumerate(groups):
        x = LEFT + at * (width + _BETWEEN)
        color, front = (("accent1", "bg1"), ("accent2", "accent4"), ("tx2", "bg1"))[at]
        title = Paragraph(Line(head), 20, front, True, "ctr", tight=True)
        slide.text(x, TOP, width, 48, Body([title], color, anchor="ctr"))
        body = plain_text(lines or [Line("")], size)
        slide.text(x, TOP + 48, width, height, Body(body, "bg2", inset=_WIDE_INSET))


_DRAW: dict[str, Callable[[list[_Item], Slide, float], None]] = {
    "cards": _cards,
    "steps": _steps,
    "stats": _stats,
}
LAYOUTS = (*_DRAW, "compare", "bullets")
