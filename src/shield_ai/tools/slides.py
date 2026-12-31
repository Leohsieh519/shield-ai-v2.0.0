"""Markdown 轉成 PowerPoint 檔（#711，docs/12-attachments-and-media.md §4）。

`#` 是封面與章節頁，每個 `##` 是一張投影片。

字的寬度與行高自己估算：放不下時先縮小，再放不下就分到下一張，不會超出頁面。
"""

import re
from dataclasses import dataclass, field
from itertools import groupby
from typing import NamedTuple

from shield_ai.tools.charts import KINDS, chart_tag
from shield_ai.tools.deck import (
    BOTTOM,
    TOP,
    WIDTH,
    Block,
    Body,
    Line,
    Row,
    Slide,
    fit,
    height_of,
    plain_text,
    save,
    text_width,
    total_height,
)
from shield_ai.tools.office import DIVIDER, INVALID, Unfit, plain, table_cells
from shield_ai.tools.palette import PALETTES, choose
from shield_ai.tools.slide_layouts import LAYOUTS, draw, guess, layout

_SIZES = (24, 22, 20, 18)
MAX_SLIDES = 200
MAX_COLUMNS = 12
MAX_ADVICE = 6
MAX_SAME = 4
MAX_TITLE = 60
"""標題最多幾個全形字；再長就算縮小也放不下兩行。"""


_HEADING = re.compile(r"\s{0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$")
_TAG = re.compile(r"\s*\{([a-z_]+)\}$")
"""標題最後的版面，例如 `{steps}`。封面寫的是配色，見 `palette.py`。"""
_FENCE = re.compile(r"\s*(?:`{3,}|~{3,})")
_RULE = re.compile(r"\s*([-*_])(?:\s*\1){2,}\s*$")
_ITEM = re.compile(r"(\s*)(?:([-*+])|(\d{1,3})[.)])\s+(.*)")
_SENTENCE = re.compile(r".{1,120}(?:[。！？；]|$)|.{1,120}", re.DOTALL)


@dataclass(slots=True)
class _Section:
    level: int
    title: str
    lines: list[str] = field(default_factory=list)


class Deck(NamedTuple):
    data: bytes
    advice: tuple[str, ...]
    """檔案做得出來，但可以更好的地方；給模型看。"""


def to_pptx(markdown: str) -> Deck:
    """轉成 .pptx。沒有標題、太長時丟出 `ValueError`，訊息給模型看。"""
    sections = _sections(INVALID.sub("", markdown))
    palette, advice = PALETTES["ocean"], list[str]()
    if sections and sections[0].level == 1:
        sections[0].title, palette, colours = choose(sections[0].title)
        advice += colours
    if not any(section.title for section in sections):
        raise ValueError("簡報至少要有一個標題：# 是封面，每個 ## 是一張投影片")
    slides: list[Slide] = []
    looks: list[tuple[str, int]] = []
    for section in sections:
        if text_width(plain(section.title)) > MAX_TITLE:
            raise ValueError(f"標題「{plain(section.title)[:20]}…」太長，最多 {MAX_TITLE} 個字")
        made, look = _slides(section, len(slides) + 1, advice)
        slides += made
        looks.append((look, len(slides)))
        if len(slides) > MAX_SLIDES:
            raise ValueError(f"簡報最多 {MAX_SLIDES} 張，請分成幾份")
    data = save(slides, plain(sections[0].title), palette)
    return Deck(data, tuple(_repeated(looks) + advice[:MAX_ADVICE]))


def _repeated(looks: list[tuple[str, int]]) -> list[str]:
    """連續很多張都是同一種版面時提醒一次。`looks` 是每個標題的版面與最後一張的編號。"""
    for name, group in groupby(enumerate(looks), key=lambda one: one[1][0]):
        same = list(group)
        if len(same) >= MAX_SAME and name in LAYOUTS:
            first = looks[same[0][0] - 1][1] + 1 if same[0][0] else 1
            return [
                f"第 {first} 到 {same[-1][1][1]} 張都是 {name} 版面，看起來會很單調："
                "有順序的用 {steps}、重點加說明用 {cards}、關鍵數字用 {stats}、"
                "兩邊對照用 {compare}、數字比較用 {bar} 加表格"
            ]
    return []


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


def _slides(section: _Section, number: int, advice: list[str]) -> tuple[list[Slide], str]:
    """這個標題的投影片，和用了哪一種版面。"""
    title, blocks = section.title, _blocks(section.lines)
    first = number == 1
    if section.level == 1:
        title = _TAG.sub("", title)
        lines = [block for block in blocks if isinstance(block, Line)]
        if len(lines) == len(blocks) and sum(height_of(line, 20, 800) for line in lines) <= 160:
            return [_cover(title, lines, first=first)], "cover"
        # 說明太長，封面放不下：標題自己一張，內容接在後面
        return [_cover(title, [], first=first), *_pages(title, blocks)], "cover"
    title, kind, columns = chart_tag(title)
    if kind:
        slide = _titled(title)
        try:
            draw(kind, columns, blocks, slide)
        except Unfit as reason:
            advice.append(f"第 {number} 張畫不了 {{{kind}}}，改用一般的排法：{reason}")
        else:
            return [slide], kind
    asked = ""
    if found := _TAG.search(title):
        title, asked = title[: found.start()], found[1]
        if asked not in LAYOUTS:
            advice.append(
                f"第 {number} 張：沒有 {{{asked}}} 版面，可以用 {'、'.join(LAYOUTS + KINDS)}"
            )
            asked = ""
    name = asked or guess(blocks)
    if name and name != "bullets":
        slide = _titled(title)
        try:
            layout(name, blocks, slide)
        except Unfit as reason:
            if asked:
                advice.append(f"第 {number} 張用不了 {{{name}}}，改成條列：{reason}")
        else:
            return [slide], name
    pages = _pages(title, blocks)
    if len(pages) > 1:
        shown = plain(title)[:20]
        advice.append(f"第 {number} 張「{shown}」放不下，分成 {len(pages)} 張；可以刪掉次要的內容")
    return pages, "table" if any(isinstance(block, Row) for block in blocks) else "bullets"


def _titled(title: str) -> Slide:
    slide = Slide()
    slide.title(title, fit(title, (30, 26, 22, 18), 820, 62))
    return slide


def _cover(title: str, lines: list[Line], *, first: bool) -> "Slide":
    slide = Slide(dark=True)
    slide.title(title, fit(title, (48, 40, 32, 26) if first else (40, 32, 26), 800, 135))
    if lines:
        slide.text(80, 318, 800, 160, Body(plain_text(lines, 20, "bg2")))
    return slide


def _pages(title: str, blocks: list[Block]) -> list["Slide"]:
    """內容由上往下排；全部放得下的最大字級，都放不下就用最小的並分頁。"""
    room = BOTTOM - TOP
    size = next((s for s in _SIZES if total_height(blocks, s) <= room), _SIZES[-1])
    pages: list[list[Block]] = [[]]
    for block in blocks:
        if total_height([*pages[-1], block], size) > room and pages[-1]:
            pages.append([])
        if total_height([block], size) > room:
            raise ValueError(f"「{plain(title)[:20]}」的表格有一列字太多，一頁放不下")
        pages[-1].append(block)
    slides = []
    for number, page in enumerate(pages, 1):
        slide = _titled(f"{title}（{number}/{len(pages)}）" if len(pages) > 1 and title else title)
        slide.flow(page, size)
        slides.append(slide)
    return slides


def _blocks(lines: list[str]) -> list[Block]:
    blocks: list[Block] = []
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
            blocks.append(Line(heading[2], "heading"))
        elif item := _ITEM.match(line):
            level = min(len(item[1].expandtabs(4)) // 2, 2)
            blocks += _split(item[4], item[3] or "bullet", level)
        else:
            blocks += _split(line.strip(" \t").removeprefix("> "), "text", 0)
    return blocks


def _split(text: str, kind: str, level: int) -> list[Line]:
    """很長的一段拆成幾段，才能分到下一張。"""
    if text_width(text) <= 200:
        return [Line(text, kind, level)]
    pieces = _SENTENCE.findall(text)
    return [Line(pieces[0], kind, level)] + [Line(piece, "text", level) for piece in pieces[1:]]


def _table(rows: list[list[str]], number: int) -> list[Row]:
    count = max(len(row) for row in rows)
    if count > MAX_COLUMNS:
        raise ValueError(f"簡報的表格最多 {MAX_COLUMNS} 欄，請拆開或改成 Excel 檔")
    rows = [row + [""] * (count - len(row)) for row in rows]
    # 欄寬照內容分配；很短或很長的欄都有限度，才不會有一欄擠成直的
    wanted = [min(max(text_width(plain(row[x])) for row in rows), 24) + 3 for x in range(count)]
    widths = tuple(WIDTH * one / sum(wanted) for one in wanted)
    return [Row(row, number, widths, rows[0]) for row in rows]
