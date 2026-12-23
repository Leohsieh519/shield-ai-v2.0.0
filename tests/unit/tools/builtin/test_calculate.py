"""calculate 測試：結果正確、危險算式在短時間內被拒絕、不會執行任意程式。"""

import time

import pytest

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.tools.base import Risk, ToolContext
from shield_ai.tools.builtin.calculate import (
    MAX_EXPRESSION_CHARS,
    CalcError,
    CalculateArgs,
    evaluate,
    format_number,
    make_calculate,
)

CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("(3 + 4) * 2", 14),
        ("7 // 2", 3),
        ("7 % 3", 1),
        ("-3 + +5", 2),
        ("2 ** 10", 1024),
        ("2 ** -1", 0.5),
        ("2^10", 1024),
        ("3×4÷2", 6),
        ("（１＋２）＊３", 9),
        ("3² + 4²", 25),
        ("10⁻²", 0.01),
        ("2¹⁰", 1024),
        ("5 − 3", 2),
        ("sqrt(16)", 4),
        ("log(100, 10)", 2),
        ("log10(1000)", 3),
        ("abs(-3)", 3),
        ("round(3.14159, 2)", 3.14),
        ("factorial(5)", 120),
        ("comb(5, 2)", 10),
        ("floor(2.7) + ceil(2.1)", 5),
        ("2 ** 4095", 2**4095),
    ],
)
def test_evaluates(expression: str, expected: float) -> None:
    assert evaluate(expression) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("ceil(110 * 1.1)", 121),
        ("floor(4.35 * 100)", 435),
        ("floor(log(1000, 10))", 3),
        ("ceil(-2.1)", -2),
        ("1 // 0.1", 10),
        ("0.3 % 0.1", 0),
        ("-7.5 // 2", -4),
        ("-7.5 % 2", 0.5),
        ("7 % -4", -1),
        ("round(2.5)", 3),
        ("round(-2.5)", -3),
        ("round(1250.5)", 1251),
        ("round(2.675, 2)", 2.68),
        ("round(0.285 * 100)", 29),
        ("round(1250, -2)", 1300),
        ("round(7, 2)", 7),
        ("round(1e300)", 10**300),
        ("round(2 ** 4095, -3) % 1000", 0),
        ("round(1.5, 100)", 1.5),
    ],
)
def test_round_half_up(expression: str, expected: float) -> None:
    assert evaluate(expression) == expected


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("1000*5%+20", 70),  # 以前當成除以 +20 的餘數，算出 0
        ("100*10%-5", 5),
        ("200 × 15％", 30),
        ("1000*(1+3%)^2", 1060.9),
        ("2/5%", 40),
        ("round(12.5%*3, 1)", 0.4),
        ("7%3", 1),
        ("7 % -3", -2),
        ("7 % (1+2)", 1),
    ],
)
def test_percentages_are_not_remainders(expression: str, expected: float) -> None:
    assert evaluate(expression) == pytest.approx(expected)


def test_percent_after_parentheses_is_rejected() -> None:
    with pytest.raises(CalcError, match="百分比"):
        evaluate("(3+2)%+1")


def test_constants_and_trig() -> None:
    assert evaluate("sin(pi / 2)") == pytest.approx(1)
    assert evaluate("e") == pytest.approx(2.718281828459045)


@pytest.mark.parametrize(
    "expression",
    [
        "9**9**9**9",
        "10**10**10",
        "2 ** 5000",
        "(2**4000) * (2**4000)",
        "factorial(100000)",
        "comb(10**6, 5000)",
        "round(5, -10**9)",
        "1" + "+1" * MAX_EXPRESSION_CHARS,
        "(" * 300 + "1" + ")" * 300,
    ],
)
def test_rejects_expensive_expressions_quickly(expression: str) -> None:
    start = time.perf_counter()
    with pytest.raises(CalcError):
        evaluate(expression)
    assert time.perf_counter() - start < 1


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os').system('echo hi')",
        "().__class__.__bases__",
        "open('x')",
        "eval('1+1')",
        "'a' * 3",
        "lambda: 1",
        "[1, 2]",
        "1 < 2",
        "True + 1",
        "1j",
        "x + 1",
        "math.sqrt(4)",
        "sqrt(*[4])",
        "sqrt(x=4)",
        "1 << 3",
    ],
)
def test_rejects_disallowed_syntax(expression: str) -> None:
    with pytest.raises(CalcError):
        evaluate(expression)


@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("1 / 0", "除以零"),
        ("1e308 * 10", "太大"),
        ("exp(1000)", "太大"),
        ("7 // 0.0", "不能除以零"),
        ("0.0 % 0", "不能除以零"),
        ("sqrt(-1)", "無法計算"),
        ("(1 + ", "無法解析"),
        ("", "空的"),
    ],
)
def test_error_messages(expression: str, message: str) -> None:
    with pytest.raises(CalcError, match=message):
        evaluate(expression)


def test_format_number() -> None:
    assert format_number(0.1 + 0.2) == "0.3"
    assert format_number(4.0) == "4"
    assert format_number(2**70) == str(2**70)


async def test_tool_returns_result() -> None:
    spec = make_calculate()
    assert spec.name == "calculate"
    assert spec.risk is Risk.NONE
    assert spec.parallel_safe
    result = await spec.func(CalculateArgs(expression="0.1 + 0.2"), CTX)
    assert not result.is_error
    assert result.content == "0.1 + 0.2 = 0.3"


async def test_tool_turns_errors_into_results() -> None:
    result = await make_calculate().func(CalculateArgs(expression="9**9**9**9"), CTX)
    assert result.is_error
    assert "計算失敗" in result.content
