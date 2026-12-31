"""Excel 公式的檢查與計算（#711）。"""

import pytest

from shield_ai.tools.formula import (
    Calculator,
    Cell,
    Format,
    Formula,
    FormulaError,
    Number,
    column_name,
    normalized,
)

MONEY = Format("NT$", True)
ROWS: list[list[Cell]] = [
    ["品名", "數量", "單價"],
    ["便當", Number(3), Number(1120, MONEY)],
    ["飲料", Number(5), Number(55.5, MONEY)],
    ["", "缺貨", ""],
]


def calculate(text: str, rows: list[list[Cell]] = ROWS) -> Number:
    result = Calculator([*rows, [Formula(text)]]).result(len(rows), 0)
    assert isinstance(result, Number)
    return result


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1+2*3", 7),
        ("(1+2)*3", 9),
        ("-2*-3", 6),
        ("10/4-1", 1.5),
        ("200*5%", 10),
        ("B2*C2+B3*C3", 3637.5),
        ("$b$2 * c2", 3360),
        ("SUM(B1:B4)", 8),
        ("sum(B2, B3, 2*10)", 28),
        ("SUM(B2:C3)", 1183.5),
        ("SUM(C3:B2)", 1183.5),
        ("AVERAGE(B2:B9)", 4),
        ("COUNT(A1:C4)", 4),
        ("MAX(C2:C3)-MIN(C2:C3)", 1064.5),
        ("ROUND(2.5,0)", 3),
        ("ROUND(-1.005*100,1)", -100.5),
        ("ROUND(1234,-2)", 1200),
        ("B2+Z99", 3),
        ("SUM(B1:XFD9999999)", 1183.5),
    ],
)
def test_results(text: str, expected: float) -> None:
    assert calculate(text).value == pytest.approx(expected)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ('WEBSERVICE("https://example.com")', "看不懂"),
        ("cmd|' /C calc'!A0", "看不懂"),
        ("VLOOKUP(A1,B1,1)", "不支援 VLOOKUP"),
        ("其他!A1", "看不懂"),
        ("Sheet2!A1", "看不懂"),
        ("B2+A2", "是文字「便當」"),
        ("B2/0", "除以 0"),
        ("SUM(A1:A4)", "沒有數字"),
        ("A5", "繞一圈"),
        ("SUM(A1:C9)", "繞一圈"),
        ("SUM(B2:B3", "少了"),
        ("1+", "沒有寫完"),
        ("B2 B3", "位置不對"),
        ("SUM(B2:3)", "沒有寫完"),
        ("ROUND(1,99)", "太大"),
    ],
)
def test_problems_are_explained(text: str, reason: str) -> None:
    with pytest.raises(FormulaError, match=reason):
        calculate(text)


def test_only_recognised_text_is_written() -> None:
    assert normalized(Formula(" sum( $b2 : c3 ) * 1.5 ")) == "SUM($B2:C3)*1.5"
    with pytest.raises(FormulaError):
        normalized(Formula("1+1&A1"))


def test_formats_follow_the_numbers() -> None:
    assert calculate("B2*C2").format == MONEY
    assert calculate("SUM(C2:C3)").format == MONEY
    assert calculate("C2*10%").format == MONEY
    assert calculate("COUNT(C2:C3)").format is None
    share = calculate("C3/C2")
    assert (share.format, share.ratio) == (None, True)
    assert not calculate("C3/C2*100").ratio


def test_dates() -> None:
    day = Format(date="yyyy-mm-dd")
    rows: list[list[Cell]] = [[Number(46000, day), Number(46010, day)]]

    assert calculate("B1-A1", rows) == Number(10)
    assert calculate("A1+7", rows) == Number(46007, day)


def test_huge_ranges_are_refused() -> None:
    rows: list[list[Cell]] = [[Number(1), Formula(f"SUM(A$1:A{at})")] for at in range(1, 1001)]
    calculator = Calculator(rows)

    with pytest.raises(FormulaError, match="合計太大"):
        for at in range(1000):
            calculator.result(at, 1)


def test_column_names() -> None:
    assert [column_name(at) for at in (0, 25, 26, 701, 702)] == ["A", "Z", "AA", "ZZ", "AAA"]
