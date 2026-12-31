"""Excel 公式：檢查、計算（#711）。

- 公式拆成 token 再重新組回去，只認得四則運算、儲存格與下面幾個函式：會連網或執行指令的公式
  （`WEBSERVICE`、`HYPERLINK`、DDE…）寫不進檔案。
- 結果要一起存進檔案：只有公式時，手機預覽與「受保護的檢視」會是空白。
"""

import datetime as dt
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple

FUNCTIONS = ("SUM", "AVERAGE", "COUNT", "MIN", "MAX", "ROUND")
MAX_READS = 200_000
"""一個檔案的公式合計最多讀幾格：每一列都加總整欄時，格數會是列數的平方。"""

_TOKEN = re.compile(
    r"\s*(?:(?P<number>(?:\d{1,15}(?:\.\d{1,15})?|\.\d{1,15})%?)(?![\d.A-Z])"
    r"|(?P<cell>\$?[A-Z]{1,3}\$?[1-9]\d{0,6})(?![\dA-Z(!])"
    r"|(?P<name>[A-Z]+)(?=\s*\()"
    r"|(?P<sign>[-+*/(),:]))"
)
_CELL = re.compile(r"\$?([A-Z]+)\$?(\d+)")


DAY_ZERO = dt.date(1899, 12, 30)
"""Excel 的日期是從這天起的天數。"""


class Format(NamedTuple):
    """數字怎麼顯示。"""

    prefix: str = ""
    comma: bool = False
    decimals: int = 0
    suffix: str = ""
    date: str = ""
    """日期的格式代碼；空字串 = 不是日期。"""

    @property
    def percent(self) -> bool:
        return self.suffix == "%"


class Number(NamedTuple):
    value: float
    format: Format | None = None
    ratio: bool = False
    """兩個數字相除（或這種結果的加總），可能要顯示成百分比。"""


@dataclass(frozen=True, slots=True)
class Formula:
    text: str


Cell = Number | Formula | str
"""空字串是空白格。"""


class FormulaError(ValueError):
    """訊息會給模型看，讓它改正。"""


def column_name(index: int) -> str:
    """0 → A、26 → AA。"""
    name = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def display(number: Number) -> str:
    """使用者在 Excel 看到的樣子，用來算欄寬與告訴模型結果。"""
    shown = number.format
    if shown is None:
        return format(number.value, ".15g")
    if shown.date:
        return (DAY_ZERO + dt.timedelta(days=int(number.value))).isoformat()
    value = number.value * (100 if shown.percent else 1)
    text = f"{abs(value):{',' if shown.comma else ''}.{shown.decimals}f}"
    return f"{'-' if value < 0 else ''}{shown.prefix}{text}{shown.suffix}"


def format_code(shown: Format | None) -> str:
    """Excel 的數字格式代碼。"""
    if shown is None or shown == Format():
        return "General"
    if shown.date:
        return shown.date
    code = "#,##0" if shown.comma else "0"
    code += f".{'0' * shown.decimals}" if shown.decimals else ""
    prefix = f'"{shown.prefix}"' if shown.prefix else ""
    return prefix + code + (shown.suffix if shown.suffix in ("", "%") else f'"{shown.suffix}"')


def _tokens(text: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    text = text.strip().upper()
    at = 0
    while at < len(text):
        found = _TOKEN.match(text, at)
        if not found or not found.lastgroup:
            raise FormulaError(f"看不懂「{text[at : at + 20]}」")
        tokens.append((found.lastgroup, found[found.lastgroup]))
        at = found.end()
    return tokens


def _round(value: float, digits: float) -> float:
    """和 Excel 一樣四捨五入；Python 的 `round` 是四捨六入五成雙。"""
    exact = Decimal(repr(value))
    return float(exact.quantize(Decimal(1).scaleb(-int(digits)), rounding=ROUND_HALF_UP))


_COMBINE: dict[str, Callable[[list[float]], float]] = {
    "SUM": sum,
    "AVERAGE": lambda values: sum(values) / len(values),
    "MIN": min,
    "MAX": max,
}


@dataclass(slots=True)
class Calculator:
    """一個工作表。列與欄從 0 算。"""

    rows: list[list[Cell]]
    _results: dict[tuple[int, int], Number] = field(default_factory=dict)
    _running: set[tuple[int, int]] = field(default_factory=set)
    _reads: int = 0

    def result(self, row: int, column: int) -> Number | str:
        """這一格的值；公式會先算好。"""
        cell = self._cell(row, column)
        if not isinstance(cell, Formula):
            return cell
        at = (row, column)
        if at not in self._results:
            if at in self._running:
                raise FormulaError("公式繞一圈又用到自己")
            self._running.add(at)
            self._results[at] = _Parser(_tokens(cell.text), self).run()
            self._running.discard(at)
        return self._results[at]

    def _cell(self, row: int, column: int) -> Cell:
        if row < len(self.rows) and column < len(self.rows[row]):
            return self.rows[row][column]
        return ""

    def numbers(self, first: tuple[int, int], last: tuple[int, int]) -> list[Number]:
        """範圍裡的數字；文字與空白略過，和 Excel 一樣。"""
        top, bottom = sorted((first[0], last[0]))
        left, right = sorted((first[1], last[1]))
        found: list[Number] = []
        for row in range(top, min(bottom + 1, len(self.rows))):
            columns = range(left, min(right + 1, len(self.rows[row])))
            self._reads += len(columns)
            if self._reads > MAX_READS:
                raise FormulaError("公式用到的範圍合計太大，請縮小範圍或直接填數字")
            for column in columns:
                value = self.result(row, column)
                if isinstance(value, Number):
                    found.append(value)
        return found


def normalized(formula: Formula) -> str:
    """寫進檔案的公式，只由認得的 token 組成。"""
    return "".join(text for _, text in _tokens(formula.text))


@dataclass(slots=True)
class _Parser:
    tokens: list[tuple[str, str]]
    sheet: Calculator
    at: int = 0

    def run(self) -> Number:
        result = self._sum()
        if self.at < len(self.tokens):
            raise FormulaError(f"「{self._peek()}」的位置不對")
        return result

    def _peek(self) -> str:
        return self.tokens[self.at][1] if self.at < len(self.tokens) else ""

    def _take(self, *expected: str) -> str:
        text = self._peek()
        if expected and text not in expected:
            raise FormulaError(f"少了「{expected[0]}」")
        self.at += 1
        return text

    def _sum(self) -> Number:
        left = self._product()
        while self._peek() in ("+", "-"):
            minus = self._take() == "-"
            right = self._product()
            shown = left.format or right.format
            if minus and left.format and right.format and left.format.date and right.format.date:
                shown = None  # 兩個日期相減是天數
            left = Number(left.value + (-right.value if minus else right.value), shown)
        return left

    def _product(self) -> Number:
        left = self._factor()
        while self._peek() in ("*", "/"):
            if self._take() == "*":
                right = self._factor()
                shown = next(
                    (one.format for one in (left, right) if one.format and not one.format.percent),
                    None,
                )
                left = Number(left.value * right.value, shown)
                continue
            right = self._factor()
            if right.value == 0:
                raise FormulaError("除以 0")
            left = Number(
                left.value / right.value, None if right.format else left.format, ratio=True
            )
        return left

    def _factor(self) -> Number:
        if self.at >= len(self.tokens):
            raise FormulaError("公式沒有寫完")
        kind, text = self.tokens[self.at]
        self.at += 1
        if kind == "number":
            percent = text.endswith("%")
            return Number(float(text.rstrip("%")) / (100 if percent else 1))
        if kind == "cell":
            return self._reference(text)
        if kind == "name":
            return self._call(text)
        if text in ("+", "-"):
            inner = self._factor()
            return inner._replace(value=-inner.value) if text == "-" else inner
        if text == "(":
            inner = self._sum()
            self._take(")")
            return inner
        raise FormulaError(f"「{text}」的位置不對")

    def _reference(self, text: str) -> Number:
        value = self.sheet.result(*_position(text))
        if isinstance(value, Number):
            return value
        if value:
            raise FormulaError(f"{text} 是文字「{value[:20]}」，不能計算")
        return Number(0)

    def _call(self, name: str) -> Number:
        if name not in FUNCTIONS:
            raise FormulaError(f"不支援 {name}")
        self._take("(")
        if name == "ROUND":
            value = self._sum()
            self._take(",")
            digits = self._sum().value
            self._take(")")
            if abs(digits) > 15:
                raise FormulaError("ROUND 的位數太大")
            return value._replace(value=_round(value.value, digits))
        values = self._argument()
        while self._take(",", ")") == ",":
            values += self._argument()
        if name == "COUNT":
            return Number(len(values))
        if not values:
            raise FormulaError(f"{name} 的範圍裡沒有數字")
        shown = next((one.format for one in values if one.format), None)
        total = _COMBINE[name]([one.value for one in values])
        return Number(total, shown, any(one.ratio for one in values))

    def _argument(self) -> list[Number]:
        """範圍、單獨一格（是文字就略過），或一段算式。"""
        if self.at < len(self.tokens) and self.tokens[self.at][0] == "cell":
            following = self.tokens[self.at + 1][1] if self.at + 1 < len(self.tokens) else ""
            if following in (":", ",", ")"):
                first = last = _position(self._take())
                if following == ":":
                    self._take(":")
                    if self.at >= len(self.tokens) or self.tokens[self.at][0] != "cell":
                        raise FormulaError("範圍沒有寫完")
                    last = _position(self._take())
                return self.sheet.numbers(first, last)
        return [self._sum()]


def _position(reference: str) -> tuple[int, int]:
    found = _CELL.fullmatch(reference)
    assert found
    column = 0
    for letter in found[1]:
        column = column * 26 + ord(letter) - 64
    return int(found[2]) - 1, column - 1
