"""`calculate`：安全的數學運算器（docs/01-architecture.md §6.3、06 §1）。

v1 用 `eval()`，`9**9**9**9` 這種算式可以讓 bot 卡死（00 文件 X2）。這裡改成：

- 用 `ast` 解析，只走訪白名單節點；**絕不呼叫 `eval`**。
- 次方先估算結果大小，每一步運算後也檢查，整數超過 `MAX_INT_BITS` 就拒絕。
- 會讓計算時間暴增的參數（`factorial`、`round` 的位數）有上限。
- 錯誤都變成 `is_error` 的工具結果，讓模型自己決定下一步。
"""

import ast
import math
import operator
import re
import unicodedata
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

MAX_EXPRESSION_CHARS = 500
MAX_INT_BITS = 4096
"""整數結果的上限（約 1200 位數）。"""
MAX_FACTORIAL = 1000
MAX_ROUND_DIGITS = 100
_ROUND_PRECISION = 2000
"""夠放 `MAX_INT_BITS` 的整數與 `MAX_ROUND_DIGITS` 位小數。"""

Number = int | float


def _exact(value: Number) -> Decimal:
    """浮點數先取 15 位有效數字（和 `format_number` 一樣），`0.285 * 100` 才會是 28.5。"""
    small = isinstance(value, float) and abs(value) < 1e15
    return Decimal(format(value, ".15g") if small else str(value))


def _round(value: Number, digits: int | None = None) -> Number:
    """四捨五入（#436）；Python 的 `round` 剛好一半時取偶數，`round(2.5)` 是 2。"""
    places = 0 if digits is None else operator.index(digits)
    if isinstance(value, int) and places >= 0:
        return value
    with localcontext(prec=_ROUND_PRECISION):
        rounded = _exact(value).quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)
    return int(rounded) if isinstance(value, int) or digits is None else float(rounded)


def _floor(value: Number) -> int:
    return math.floor(_exact(value))


def _ceil(value: Number) -> int:
    """`110 * 1.1` 存成 121.00000000000001，直接進位會變成 122（#477）。"""
    return math.ceil(_exact(value))


def _floordiv(left: Number, right: Number) -> Number:
    if (isinstance(left, int) and isinstance(right, int)) or right == 0:
        return left // right
    with localcontext(prec=_ROUND_PRECISION):
        return float(math.floor(_exact(left) / _exact(right)))


def _mod(left: Number, right: Number) -> Number:
    """和 Python 一樣，餘數的正負號跟著除數。"""
    if (isinstance(left, int) and isinstance(right, int)) or right == 0:
        return left % right
    with localcontext(prec=_ROUND_PRECISION):
        a, b = _exact(left), _exact(right)
        return float(a - b * math.floor(a / b))


_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: _floordiv,
    ast.Mod: _mod,
}
_CONSTANTS: dict[str, float] = {"pi": math.pi, "e": math.e, "tau": math.tau}
_FUNCS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "round": _round,
    "sqrt": math.sqrt,
    "cbrt": math.cbrt,
    "exp": math.exp,
    "log": math.log,
    "log2": math.log2,
    "log10": math.log10,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "degrees": math.degrees,
    "radians": math.radians,
    "floor": _floor,
    "ceil": _ceil,
    "factorial": math.factorial,
    "gcd": math.gcd,
    "lcm": math.lcm,
    "comb": math.comb,
    "perm": math.perm,
}
_REPLACEMENTS = {"×": "*", "÷": "/", "^": "**", "−": "-"}
_SUPERSCRIPT = re.compile("[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+")

_AFTER_PERCENT = r"%(?=\s*(?:[-+*/),]|$))"
_PERCENT = re.compile(r"(?<![\w.])((?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)" + _AFTER_PERCENT)
"""百分比：緊接在數字後面，而且後面沒有另一個數字。不換掉的話，`1000*5%+20` 會變成
除以 `+20` 的餘數（#539）；取餘數的 `7%3`、`7 % -3` 不變。"""
_GROUP_PERCENT = re.compile(r"\)" + _AFTER_PERCENT)


class CalcError(Exception):
    """算式不被允許或算不出來；訊息會直接給模型看。"""


class CalculateArgs(BaseModel):
    expression: str = Field(
        description=(
            "Math expression, e.g. `(3 + 4) * 2`, `2 ** 10`, `sqrt(2)`, `log(100, 10)`. "
            "Supports + - * / // % ** (`5%` is a percentage, `7 % 3` a remainder), parentheses, "
            "common math functions, pi and e"
        )
    )


def normalize(expression: str) -> str:
    """全形轉半形（NFKC），並把 `×` `÷` `^` `−`、上標次方和百分比換成 Python 寫法。"""
    # 上標要先換：NFKC 會把 `5²` 變成 `52`，算出錯的答案
    text = _SUPERSCRIPT.sub(lambda m: f"**({m[0]})", expression)
    text = unicodedata.normalize("NFKC", text)
    for old, new in _REPLACEMENTS.items():
        text = text.replace(old, new)
    return _PERCENT.sub(r"(\1/100)", text).strip()


def evaluate(expression: str) -> Number:
    """計算算式；不允許或算不出來時拋出 `CalcError`。"""
    text = normalize(expression)
    if not text:
        raise CalcError("算式是空的")
    if len(text) > MAX_EXPRESSION_CHARS:
        raise CalcError(f"算式太長（上限 {MAX_EXPRESSION_CHARS} 字）")
    if _GROUP_PERCENT.search(text):
        raise CalcError("括號後面的百分比請寫成 `/ 100`")
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError, RecursionError) as e:
        raise CalcError("算式的寫法有誤，無法解析") from e
    try:
        return _check(_eval(tree.body))
    except ZeroDivisionError as e:
        raise CalcError("不能除以零") from e
    except OverflowError as e:
        raise CalcError("結果太大，超出可以計算的範圍") from e
    except (ValueError, TypeError) as e:
        raise CalcError(f"無法計算：{e}") from e
    except RecursionError as e:
        raise CalcError("算式太複雜") from e


def _check(value: Any) -> Number:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise CalcError("結果不是數字")
    if isinstance(value, int) and value.bit_length() > MAX_INT_BITS:
        raise CalcError("結果太大，超出可以計算的範圍")
    if isinstance(value, float) and not math.isfinite(value):
        raise CalcError("結果太大或不是有效的數字")
    return value


def _eval(node: ast.expr) -> Number:
    match node:
        case ast.Constant(value=value) if isinstance(value, int | float) and not isinstance(
            value, bool
        ):
            return _check(value)
        case ast.Name(id=name) if name in _CONSTANTS:
            return _CONSTANTS[name]
        case ast.UnaryOp(op=ast.UAdd() | ast.USub() as op, operand=operand):
            value = _eval(operand)
            return value if isinstance(op, ast.UAdd) else -value
        case ast.BinOp(left=left, op=ast.Pow(), right=right):
            return _check(_pow(_eval(left), _eval(right)))
        case ast.BinOp(left=left, op=op, right=right) if type(op) in _BIN_OPS:
            return _check(_BIN_OPS[type(op)](_eval(left), _eval(right)))
        case ast.Call(func=ast.Name(id=name), args=args, keywords=[]) if name in _FUNCS:
            values = [_eval(arg) for arg in args if not isinstance(arg, ast.Starred)]
            if len(values) != len(args):
                raise CalcError("不支援這種寫法")
            _check_args(name, values)
            return _check(_FUNCS[name](*values))
        case ast.Name(id=name) | ast.Call(func=ast.Name(id=name)):
            raise CalcError(f"不支援 `{name}`")
    raise CalcError("算式裡有不支援的寫法（只能用數字、運算子、括號與數學函式）")


def _pow(base: Number, exponent: Number) -> Number:
    """先估算結果大小，避免 `9**9**9` 這類算式算到卡死。"""
    if (
        isinstance(base, int)
        and isinstance(exponent, int)
        and exponent > 0
        and abs(base) > 1
        and exponent * math.log2(abs(base)) > MAX_INT_BITS
    ):
        raise CalcError("結果太大，超出可以計算的範圍")
    return base**exponent


def _check_args(name: str, values: list[Number]) -> None:
    if name in {"factorial", "comb", "perm"} and any(
        isinstance(v, int) and v > MAX_FACTORIAL for v in values
    ):
        raise CalcError(f"`{name}` 的參數上限是 {MAX_FACTORIAL}")
    if name == "round" and len(values) == 2 and abs(values[1]) > MAX_ROUND_DIGITS:
        raise CalcError(f"`round` 的位數上限是 {MAX_ROUND_DIGITS}")


def format_number(value: Number) -> str:
    """整數原樣輸出；浮點數取 15 位有效數字（避免 `0.30000000000000004`）。"""
    if isinstance(value, int):
        return str(value)
    return format(value, ".15g")


def make_calculate() -> ToolSpec:
    async def run(args: CalculateArgs, ctx: ToolContext) -> ToolResult:
        try:
            value = evaluate(args.expression)
        except CalcError as e:
            return ToolResult(f"計算失敗：{e}", is_error=True)
        return ToolResult(f"{normalize(args.expression)} = {format_number(value)}")

    return ToolSpec(
        name="calculate",
        description="Evaluate a math expression exactly.",
        when_to_use=(
            "error-prone arithmetic: many numbers, large values, percentages, powers, roots, "
            "trigonometry, logarithms, factorials."
        ),
        when_not_to_use="arithmetic you can do in your head.",
        args_model=CalculateArgs,
        func=run,
        risk=Risk.NONE,
        flag="tools.calculate",
        timeout_s=5,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_calculate()
