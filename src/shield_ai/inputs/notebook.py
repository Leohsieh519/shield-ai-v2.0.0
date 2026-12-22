"""Jupyter 筆記本（.ipynb）→ 文字：留下每一格的內容與文字輸出。

.ipynb 是 JSON，圖表以 base64 存在裡面，一張就有幾萬到幾十萬字；整份當文字讀時，
後面的程式會因為超過長度上限被切掉（#456）。
"""

import json
import re
from typing import Any

_KINDS = {"code": "程式", "markdown": "文字", "raw": "原始文字"}
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
"""錯誤訊息裡的終端機顏色碼。"""
IMAGE_OUTPUT = "（圖片輸出，沒有讀取）"


def extract(text: str) -> str | None:
    """不是筆記本時回傳 `None`，由呼叫端照一般文字處理。"""
    if not text.lstrip().startswith("{") or '"nbformat"' not in text:
        return None
    try:
        book = json.loads(text)
        cells = book["cells"]
        if not isinstance(book["nbformat"], int) or not cells:
            return None
        return "\n\n".join(_cell(number, cell) for number, cell in enumerate(cells, 1))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None


def _cell(number: int, cell: dict[str, Any]) -> str:
    kind = _KINDS.get(cell["cell_type"], cell["cell_type"])
    lines = [f"〔第 {number} 格：{kind}〕", _joined(cell["source"])]
    outputs = [t for output in cell.get("outputs", []) if (t := _output(output).strip())]
    if outputs:
        lines += ["〔輸出〕", *outputs]
    return "\n".join(lines)


def _output(output: dict[str, Any]) -> str:
    if output["output_type"] == "stream":
        return _joined(output["text"])
    if output["output_type"] == "error":
        return _ANSI.sub("", "\n".join(output["traceback"]))
    data = output["data"]
    parts = [_joined(data["text/plain"])] if "text/plain" in data else []
    if any(mime.startswith("image/") for mime in data):
        parts.append(IMAGE_OUTPUT)
    return "\n".join(parts)


def _joined(value: str | list[str]) -> str:
    """nbformat 的多行文字可以是一個字串，或一行一個、行尾自帶換行的清單。"""
    return "".join(value)
