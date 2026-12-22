"""Word 的自動編號：「第一條」「1.2.3」不在文字裡，要依 `numbering.xml` 的設定數出來（#446）。

計數的規則（ECMA-376 §17.9）：引用同一個 `abstractNum` 的清單接著數；出現上層的編號時，下層重新
開始；`startOverride` 讓清單從指定的數字重新開始。編號可以寫在段落上，也可以來自段落樣式。
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from xml.etree.ElementTree import Element

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

_CHINESE = "零一二三四五六七八九"
_FORMAL = "零壹貳參肆伍陸柒捌玖"
_FORMAL_SIMPLIFIED = "零壹贰叁肆伍陆柒捌玖"


def _chinese(number: int, digits: str = _CHINESE, units: str = "十百千") -> str:
    """12 → 十二、105 → 一百零五。超過 9999 的照數字寫。"""
    if not 0 < number < 10_000:
        return str(number)
    text, zero = "", False
    for power in (3, 2, 1, 0):
        digit = number // 10**power % 10
        if digit == 0:
            zero = bool(text)
            continue
        text += ("零" if zero else "") + digits[digit] + (units[power - 1] if power else "")
        zero = False
    return text[1:] if digits == _CHINESE and text.startswith("一十") else text


def _roman(number: int) -> str:
    if not 0 < number < 4000:
        return str(number)
    text = ""
    for value, symbol in (
        (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
        (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
    ):  # fmt: skip
        text += symbol * (number // value)
        number %= value
    return text


def _letter(number: int) -> str:
    """1 → A、27 → AA、28 → BB；Word 最多到 780（30 個字母）。"""
    if not 0 < number <= 780:
        return str(number)
    return chr(65 + (number - 1) % 26) * ((number - 1) // 26 + 1)


def _cycle(symbols: str) -> Callable[[int], str]:
    return lambda number: symbols[number - 1] if 0 < number <= len(symbols) else str(number)


_FORMATS: dict[str, Callable[[int], str]] = {
    "decimalZero": lambda n: f"{n:02}",
    "upperRoman": _roman,
    "lowerRoman": lambda n: _roman(n).lower(),
    "upperLetter": _letter,
    "lowerLetter": lambda n: _letter(n).lower(),
    "ideographTraditional": _cycle("甲乙丙丁戊己庚辛壬癸"),
    "ideographZodiac": _cycle("子丑寅卯辰巳午未申酉戌亥"),
    "decimalEnclosedCircle": _cycle("①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"),
    "decimalEnclosedCircleChinese": _cycle("①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"),
    "ideographLegalTraditional": lambda n: _chinese(n, _FORMAL, "拾佰仟"),
    "chineseLegalSimplified": lambda n: _chinese(n, _FORMAL_SIMPLIFIED, "拾佰仟"),
    "none": lambda n: "",
    **dict.fromkeys(
        (
            "chineseCounting", "chineseCountingThousand", "taiwaneseCounting",
            "taiwaneseCountingThousand", "ideographDigital", "japaneseCounting",
        ),
        _chinese,
    ),
}  # fmt: skip
"""`w:numFmt` → 寫法；沒列到的（`decimal` 和少見的外文數字）寫成阿拉伯數字。"""


def _value(parent: Element | None, path: str) -> str | None:
    found = None if parent is None else parent.find("/".join(_W + tag for tag in path.split("/")))
    return None if found is None else found.get(f"{_W}val")


def _number(parent: Element | None, path: str) -> int | None:
    value = _value(parent, path)
    return None if value is None else int(value)


@dataclass(frozen=True, slots=True)
class _Level:
    start: int
    format: str
    text: str
    """編號的樣子，例如 `第%1條`、`%1.%2`；`%N` 是第 N 層的數字。"""
    restart: int
    """比這一層高（數字小於它）的編號出現時重新開始；0 = 一直往下數。"""
    legal: bool
    """上層的數字一律寫成阿拉伯數字：「第一章」底下是「1.1」，不是「一.1」。"""
    style: str | None


@dataclass(frozen=True, slots=True)
class _List:
    abstract: str
    levels: dict[int, _Level]
    overrides: dict[int, int]


@dataclass(frozen=True, slots=True)
class _Style:
    number: str | None
    level: int | None
    based_on: str | None


@dataclass(slots=True)
class Numbering:
    """依文件順序對每個段落呼叫一次 `label`。"""

    styles: dict[str, _Style] = field(default_factory=dict)
    lists: dict[str, _List] = field(default_factory=dict)
    _counts: dict[str, dict[int, int]] = field(default_factory=dict)
    _started: set[tuple[str, int]] = field(default_factory=set)

    def label(self, paragraph: Element) -> str:
        """這個段落的編號，例如 `第三條`；項目符號是 `-`，沒有編號是空字串。"""
        properties = paragraph.find(f"{_W}pPr")
        style = _value(properties, "pStyle")
        inherited = _inherited(self.styles, style)
        number = _value(properties, "numPr/numId") or inherited.number
        numbered = self.lists.get(number or "")
        if number is None or numbered is None:
            return ""
        index = _number(properties, "numPr/ilvl")
        if index is None:
            linked = (i for i, level in numbered.levels.items() if style and level.style == style)
            index = inherited.level if inherited.level is not None else next(linked, 0)
        level = numbered.levels.get(index)
        if level is None:
            return ""
        counts = self._counts.setdefault(numbered.abstract, {})
        self._advance(number, numbered, index, counts)
        if level.format == "bullet":
            return "-"

        def digit(match: re.Match[str]) -> str:
            position = int(match[1]) - 1
            shown = numbered.levels.get(position)
            if shown is None:
                return ""
            count = counts.get(position, shown.start)
            plain = level.legal and position != index
            return str(count) if plain else _FORMATS.get(shown.format, str)(count)

        return re.sub(r"%([1-9])", digit, level.text).strip()

    def _advance(self, number: str, numbered: _List, index: int, counts: dict[int, int]) -> None:
        override = numbered.overrides.get(index)
        if override is not None and (number, index) not in self._started:
            counts[index] = override
        else:
            counts[index] = counts.get(index, numbered.levels[index].start - 1) + 1
        self._started.add((number, index))
        for deeper, level in numbered.levels.items():
            if deeper > index and index < level.restart:
                counts.pop(deeper, None)


def _inherited(styles: dict[str, _Style], style: str | None) -> _Style:
    """樣式（和它繼承的樣式）設定的編號。"""
    number, level, seen = None, None, set()
    while style is not None and style in styles and style not in seen:
        seen.add(style)
        current = styles[style]
        number = current.number if number is None else number
        level = current.level if level is None else level
        style = current.based_on
    return _Style(number, level, None)


def _level(element: Element) -> _Level:
    index = int(element.get(f"{_W}ilvl", "0"))
    start, restart = _number(element, "start"), _number(element, "lvlRestart")
    legal = element.find(f"{_W}isLgl")
    return _Level(
        1 if start is None else start,
        _value(element, "numFmt") or "decimal",
        _value(element, "lvlText") or "",
        index if restart is None else restart,
        legal is not None and legal.get(f"{_W}val", "1") not in ("0", "false", "off"),
        _value(element, "pStyle"),
    )


def _levels(parent: Element) -> dict[int, _Level]:
    return {int(e.get(f"{_W}ilvl", "0")): _level(e) for e in parent.findall(f"{_W}lvl")}


def read_numbering(styles_xml: Element | None, numbering_xml: Element | None) -> Numbering:
    if numbering_xml is None:
        return Numbering()
    styles = {
        style.get(f"{_W}styleId", ""): _Style(
            _value(style, "pPr/numPr/numId"),
            _number(style, "pPr/numPr/ilvl"),
            _value(style, "basedOn"),
        )
        for style in (() if styles_xml is None else styles_xml.iter(f"{_W}style"))
    }
    abstracts = {
        abstract.get(f"{_W}abstractNumId", ""): abstract
        for abstract in numbering_xml.findall(f"{_W}abstractNum")
    }
    numbers = {num.get(f"{_W}numId", ""): num for num in numbering_xml.findall(f"{_W}num")}
    lists = {}
    for number, num in numbers.items():
        key = _value(num, "abstractNumId") or ""
        link = _value(abstracts.get(key), "numStyleLink")
        if link is not None and link in styles:  # 清單樣式：真正的設定在樣式指到的那一份
            key = _value(numbers.get(styles[link].number or ""), "abstractNumId") or key
        if key not in abstracts:
            continue
        levels, overrides = _levels(abstracts[key]), {}
        for override in num.findall(f"{_W}lvlOverride"):
            levels |= _levels(override)
            start = _number(override, "startOverride")
            if start is not None:
                overrides[int(override.get(f"{_W}ilvl", "0"))] = start
        lists[number] = _List(key, levels, overrides)
    return Numbering(styles, lists)
