"""上標數字：網頁的 `<sup>` 與 Office 的上標去掉格式後，`10³` 會變成 `103`（#441）。"""

import re

_DIGITS = str.maketrans("0123456789+-−", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻")
_NUMBER = re.compile(r"\s*[+\-−]?[0-9]+\s*")


def superscript(text: str) -> str:
    """只有數字與正負號時換成 Unicode 上標；其他文字（註腳 `[1]`、`1st` 的 `st`）不變。"""
    return text.translate(_DIGITS) if _NUMBER.fullmatch(text) else text
