"""Markdown 轉 Excel（#711）：用 `openpyxl` 與 bot 自己的讀取程式讀回來核對。"""

import datetime as dt
import io
import time
import zipfile
from xml.etree import ElementTree

import openpyxl
import pytest
from openpyxl.worksheet.worksheet import Worksheet

from shield_ai.inputs.office import extract
from shield_ai.tools.excel import to_xlsx

SPENDING = """# 支出
| 日期 | 項目 | 數量 | 單價 | 小計 | 占比 |
|---|---|---:|---|---|---|
| 2026-12-01 | 便當 | 3 | NT$1,120 | =C2*D2 | =E2/E$4 |
| 2026-12-02 | **飲料** | 5 | NT$55.5 | =C3*D3 | =E3/E$4 |
| 合計 |  | =SUM(C2:C3) |  | **=SUM(E2:E3)** |  |
"""


def sheets(markdown: str, *, values: bool = False) -> list[Worksheet]:
    book = openpyxl.load_workbook(io.BytesIO(to_xlsx(markdown).data), data_only=values)
    return list(book.worksheets)


def values(markdown: str) -> list[list[object]]:
    return [[cell.value for cell in row] for row in sheets(markdown, values=True)[0].rows]


def first(cell: str) -> tuple[object, str]:
    """表格裡只有這一格資料時，讀回來的值與格式。"""
    found = sheets(f"| 欄 |\n|---|\n| {cell} |", values=True)[0]["A2"]
    return found.value, found.number_format


def test_formulas_are_stored_with_their_results() -> None:
    written, computed = sheets(SPENDING)[0], sheets(SPENDING, values=True)[0]

    assert written["E2"].value == "=C2*D2"
    assert written["E4"].value == "=SUM(E2:E3)"
    assert [computed[at].value for at in ("E2", "E3", "E4", "C4")] == [3360, 277.5, 3637.5, 8]
    assert computed["E4"].number_format == '"NT$"#,##0.00'
    assert computed["F2"].number_format == "0.0%"
    assert computed["C4"].number_format == "General"
    assert to_xlsx(SPENDING).results[-1] == "支出!E4 = NT$3,637.50"
    assert "3637.5" in "\n".join(extract("xlsx", to_xlsx(SPENDING).data, 10_000).chunks)


@pytest.mark.parametrize(
    ("cell", "value", "code"),
    [
        ("120", 120, "General"),
        ("-1,234.50", -1234.5, "#,##0.00"),
        ("\u22125", -5, "General"),
        ("$12", 12, '"$"#,##0'),
        ("1,500 元", 1500, '#,##0"元"'),
        ("95%", 0.95, "0%"),
        ("8.5％", 0.085, "0.0%"),
        ("0912345678", "0912345678", "General"),
        ("1234567890123456", "1234567890123456", "General"),
        ("1,23", "1,23", "General"),
        ("8–11 級", "8–11 級", "General"),
        ("2026/1/5", dt.datetime(2026, 1, 5), "yyyy/m/d"),
        ("2026-02-30", "2026-02-30", "General"),
        ("**粗體** 和 `code`", "粗體 和 code", "General"),
        ("[官網](https://example.com/a)", "官網（https://example.com/a）", "General"),
        (r"A \| B", "A | B", "General"),
        ("上<br>下", "上\n下", "General"),
        ("<b>&\x01", "<b>&", "General"),
    ],
)
def test_cells(cell: str, value: object, code: str) -> None:
    assert first(cell) == (value, code)


def test_dangerous_formulas_are_refused() -> None:
    with pytest.raises(ValueError, match=r"表!A2 的公式.*直接填算好的值"):
        to_xlsx('# 表\n| a |\n|---|\n| =HYPERLINK("https://example.com") |')


def test_each_table_is_a_sheet() -> None:
    markdown = (
        "# 2026 年\n\n## 一月/收入\n| a |\n|---|\n| 1 |\n\n| b |\n|---|\n| 2 |\n"
        "## 一月/收入\n| c |\n|---|\n| 3 |\n## "
        + "很長" * 20
        + "\n| d |\n|---|\n| 4 |\n## 說明\n文字"
    )

    names = [sheet.title for sheet in sheets(markdown)]

    assert names == ["一月 收入", "一月 收入 2", "一月 收入 3", "很長" * 15 + "很", "說明"]


def test_text_goes_below_the_table() -> None:
    """公式照「資料從第 2 列開始」寫，所以表格前面的文字不能把表格往下推。"""
    markdown = "這是說明\n| a | b |\n|---|---|\n| 1 | =A2*2 |\n\n- 來源：**官網**"

    assert values(markdown) == [
        ["a", "b"],
        [1, 2],
        [None, None],
        ["這是說明", None],
        ["- 來源：官網", None],
    ]


def test_rows_added_later_and_uneven_rows() -> None:
    markdown = "| a | b |\n|---|---|\n| 1 |\n\n| 2 | 3 | 4 |"

    assert values(markdown) == [["a", "b", None], [1, None, None], [2, 3, 4]]


def test_layout() -> None:
    sheet = sheets(SPENDING)[0]

    assert sheet.freeze_panes == "A2"
    assert sheet.auto_filter.ref == "A1:F3"  # 合計列不參加篩選與排序
    assert sheet["A1"].font.b and sheet["A4"].font.b and not sheet["A2"].font.b
    assert sheet.column_dimensions["E"].width > 10
    assert [sheet[at].alignment.horizontal for at in ("B1", "C1", "E1")] == [None, "right", "right"]


def test_results_have_no_needless_decimals() -> None:
    markdown = (
        "| 單價 | 小計 | 佔比 | 平均 |\n|---|---|---|---|\n"
        "| $2.50 | =A2*4 | =B2/B$4 | =A2/3 |\n| $7.50 | =A3*4 | =B3/B$4 | =A3/3 |\n"
        "| 合計 | =SUM(B2:B3) | =SUM(C2:C3) | |"
    )

    results = to_xlsx(markdown).results

    assert [line.split(" = ")[1] for line in results] == [
        *("$10", "25%", "$0.83", "$30", "75%", "$2.50"),
        *("$40", "100%"),
    ]


@pytest.mark.parametrize("markdown", ["", "只有文字", "# 標題\n沒有 | 分隔線"])
def test_a_table_is_required(markdown: str) -> None:
    with pytest.raises(ValueError, match="至少要有一個"):
        to_xlsx(markdown)


def test_long_cells_are_refused() -> None:
    with pytest.raises(ValueError, match="一格的上限"):
        to_xlsx(f"| a |\n|---|\n| {'字' * 33_000} |")


def test_deep_formulas_do_not_crash() -> None:
    chain = "".join(f"| =A{at + 1}+1 |\n" for at in range(2, 5000))

    with pytest.raises(ValueError, match="太複雜"):
        to_xlsx(f"| a |\n|---|\n{chain}| 1 |")


def test_a_full_size_file_is_quick() -> None:
    rows = "".join(f"| 台北市 | 1,234 | 56.7 | =B{at}*C{at} |\n" for at in range(2, 2900))

    started = time.perf_counter()
    to_xlsx(f"| 縣市 | 數量 | 單價 | 小計 |\n|---|---|---|---|\n{rows}")

    assert time.perf_counter() - started < 3


def test_colours_can_be_chosen() -> None:
    table = "| a |\n|---|\n| 1 |"

    default, forest, custom = (
        sheets(f"# 支出{tag}\n{table}")[0] for tag in ("", " {forest}", " {#7A2E2E}")
    )

    assert [one.title for one in (default, forest, custom)] == ["支出"] * 3
    assert [one["A1"].fill.fgColor.rgb for one in (default, forest, custom)] == [
        "FF13315C",
        "FF1F4D3D",
        "FF7A2E2E",
    ]
    assert "太淺" in to_xlsx(f"# 支出 {{#FFD400}}\n{table}").advice[0]
    with pytest.raises(ValueError, match="沒有「pink」這套配色"):
        to_xlsx(f"# 支出 {{pink}}\n{table}")


CHART = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"


@pytest.mark.parametrize("kind", ["bar", "line", "pie"])
def test_chart_follows_the_cells(kind: str) -> None:
    made = to_xlsx(
        f"# 旅費 {{{kind}}} {{forest}}\n| 項目 | 單價 | 晚 | 小計 |\n|---|---|---|---|\n"
        "| 住宿 | $2,400 | 3 | =B2*C2 |\n| 交通 | $1,490 | 2 | =B3*C3 |\n| 合計 | | | =SUM(D2:D3) |"
    )

    assert made.advice == ()
    with zipfile.ZipFile(io.BytesIO(made.data)) as file:
        chart = ElementTree.fromstring(file.read("xl/charts/chart1.xml"))
        assert b"<drawing " in file.read("xl/worksheets/sheet1.xml")
        assert b"/xl/charts/chart1.xml" in file.read("[Content_Types].xml")
    assert chart.find(f".//{CHART}{kind}Chart") is not None
    assert [one.text for one in chart.iter(f"{CHART}f")] == [
        "'旅費'!$D$1",
        "'旅費'!$A$2:$A$3",
        "'旅費'!$D$2:$D$3",
    ]
    # 公式的結果也要存進圖表，手機預覽才畫得出來
    assert [one.text for one in chart.findall(f".//{CHART}val//{CHART}v")] == ["7200.0", "2980.0"]
    sheet = openpyxl.load_workbook(io.BytesIO(made.data)).active
    assert sheet is not None and sheet.title == "旅費"


def test_chart_that_cannot_be_drawn_keeps_the_table() -> None:
    made = to_xlsx("# 名單 {pie}\n| 姓名 | 備註 |\n|---|---|\n| 甲 | 無 |")

    assert made.advice == ("工作表「名單」沒有畫圖表：圖表要有一欄名稱和至少一欄數字",)
    assert sheets("# 名單 {pie}\n| 姓名 | 備註 |\n|---|---|\n| 甲 | 無 |")[0]["A2"].value == "甲"


def test_filter_button_does_not_cover_the_column_name() -> None:
    sheet = sheets("| 項目 | 數量 |\n|---|---|\n| a | 1 |")[0]

    assert sheet["B1"].alignment.indent == 2
