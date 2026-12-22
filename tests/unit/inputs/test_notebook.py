"""Jupyter 筆記本與 RTF：讀到內容，不是檔案的原始碼（#456）。"""

import json
from typing import Any

import pytest

from shield_ai.inputs.files import MAX_TEXT_CHARS, RTF, to_input_file


def _book(*cells: dict[str, Any]) -> bytes:
    return json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": cells}).encode()


def _code(source: list[str], *outputs: dict[str, Any]) -> dict[str, Any]:
    return {"cell_type": "code", "source": source, "outputs": list(outputs)}


def test_cells_after_a_chart_are_read() -> None:
    chart = {
        "output_type": "display_data",
        "data": {"image/png": "A" * MAX_TEXT_CHARS, "text/plain": ["<Figure size 640x480>"]},
    }
    printed = {"output_type": "stream", "name": "stdout", "text": ["平均 3.5\n"]}
    data = _book(
        {"cell_type": "markdown", "source": "# 成績分析"},
        _code(["import pandas as pd\n", "df.plot()"], chart),
        _code(["print(mean)"], printed),
    )
    file = to_input_file(1, "hw.ipynb", data)
    assert file.kind == "text" and file.label == "Jupyter 筆記本" and not file.note
    assert file.text == (
        "〔第 1 格：文字〕\n# 成績分析\n\n"
        "〔第 2 格：程式〕\nimport pandas as pd\ndf.plot()\n"
        "〔輸出〕\n<Figure size 640x480>\n（圖片輸出，沒有讀取）\n\n"
        "〔第 3 格：程式〕\nprint(mean)\n〔輸出〕\n平均 3.5"
    )


def test_error_output_without_color_codes() -> None:
    error = {
        "output_type": "error",
        "ename": "NameError",
        "evalue": "x",
        "traceback": ["\x1b[0;31mNameError\x1b[0m: name 'x' is not defined"],
    }
    file = to_input_file(1, "a.ipynb", _book(_code(["x"], error)))
    assert file.text.endswith("〔輸出〕\nNameError: name 'x' is not defined")


@pytest.mark.parametrize(
    "text",
    [
        '{"name": "一般 JSON"}',
        '{"nbformat": 4, "cells": "不是清單"}',
        '{"nbformat": 3, "worksheets": []}',
        '{"nbformat": 4, "cells": [',
    ],
)
def test_other_json_is_kept_as_is(text: str) -> None:
    file = to_input_file(1, "a.json", text.encode())
    assert file.text == text and file.label == ""


def test_rtf_asks_for_docx() -> None:
    file = to_input_file(1, "報告.rtf", rb"{\rtf1\ansi\ansicpg950 \'a4\'a4\'a4\'e5}")
    assert file.kind == "unsupported" and file.note == RTF
