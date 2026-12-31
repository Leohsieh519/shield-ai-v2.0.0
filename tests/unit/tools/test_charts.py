"""Office 原生圖表：從表格挑資料（#711）。"""

import pytest

from shield_ai.tools.charts import Chart, Kind, chart_tag, pick
from shield_ai.tools.formula import Format, Number
from shield_ai.tools.office import Unfit

MONEY = Format("$", True)
HEADER = ["項目", "數量", "小計"]
ROWS: list[list[Number | str]] = [
    ["住宿", Number(3), Number(7200, MONEY)],
    ["交通", Number(2), Number(2980, MONEY)],
    ["合計", "", Number(10180, MONEY)],
]


def _pick(kind: Kind = "bar", names: tuple[str, ...] = ()) -> Chart:
    return pick(kind, HEADER, ROWS, names)


def test_tag_is_taken_out_of_the_title() -> None:
    assert chart_tag("營收 {bar：季度、去年, 今年} {forest}") == (
        "營收 {forest}",
        "bar",
        ["季度", "去年", "今年"],
    )
    assert chart_tag("支出 {pie}") == ("支出", "pie", [])
    assert chart_tag("流程 {steps}") == ("流程 {steps}", None, [])


def test_total_is_left_out_and_mixed_units_use_the_last_column() -> None:
    """數量和金額畫在一起時，數量會變成看不到的一條線；合計會變成最高的一條。"""
    chart = _pick()

    assert chart.labels == ["住宿", "交通"]
    assert [(one.name, one.column, one.values) for one in chart.series] == [
        ("小計", 2, [7200, 2980])
    ]
    assert chart.code == '"$"#,##0'


def test_columns_can_be_named() -> None:
    assert [one.name for one in _pick(names=("項目", "數量")).series] == ["數量"]


def test_columns_of_one_unit_are_drawn_together() -> None:
    rows = [[quarter, Number(1), Number(2)] for quarter in ("Q1", "Q2")]

    assert len(pick("line", ["季度", "去年", "今年"], rows, ()).series) == 2
    assert [one.name for one in pick("pie", ["季度", "去年", "今年"], rows, ()).series] == ["今年"]


@pytest.mark.parametrize(
    ("kind", "names", "rows", "reason"),
    [
        ("bar", ("項目", "單價"), ROWS, "沒有「單價」"),
        ("bar", ("數量", "項目"), ROWS, "「項目」不全是數字"),
        ("bar", (), [["住宿", "三晚", "很貴"]] * 2, "至少一欄數字"),
        ("bar", (), ROWS[:1], "2 到 20 筆"),
        ("pie", ("項目", "數量", "小計"), ROWS, "只能畫一欄"),
        ("pie", (), ROWS[:1] * 7, "合併成「其他」"),
        ("pie", (), [["a", "", Number(0)], ["b", "", Number(1)]], "大於 0"),
    ],
)
def test_unsuitable_tables(
    kind: Kind, names: tuple[str, ...], rows: list[list[Number | str]], reason: str
) -> None:
    with pytest.raises(Unfit, match=reason):
        pick(kind, HEADER, rows, names)
