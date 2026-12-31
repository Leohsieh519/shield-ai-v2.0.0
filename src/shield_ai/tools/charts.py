"""Office 原生圖表：長條圖、折線圖、圓餅圖（#711）。Excel 與簡報共用。

圖表同時存「資料在哪幾格」與目前的數字：前者讓圖跟著儲存格更新，後者讓手機預覽畫得出來。
"""

import re
from collections.abc import Sequence
from typing import Literal, NamedTuple
from xml.sax.saxutils import escape, quoteattr

from shield_ai.tools.formula import Format, Number, column_name, display, format_code
from shield_ai.tools.office import OFFICE, Unfit

Kind = Literal["bar", "line", "pie"]
KINDS: tuple[Kind, ...] = ("bar", "line", "pie")
CHART = "http://schemas.openxmlformats.org/drawingml/2006/chart"
TOTAL = re.compile(r"(?:合計|總計|總和|小計|平均|total|sum|average)\s*[:：]?", re.IGNORECASE)

CHART_TAG = re.compile(r"\s*\{(bar|line|pie)(?:\s*[:：]\s*([^{}]*))?\}")

MAX_SERIES = 4
_MOST = {"bar": 20, "line": 200, "pie": 6}
_MANY = 8
"""超過這麼多項的長條圖改成橫的，名稱才放得下。"""


class Series(NamedTuple):
    name: str
    column: int
    values: list[float | None]


class Chart(NamedTuple):
    kind: Kind
    labels: list[str]
    label_column: int
    series: list[Series]
    code: str
    """數字的格式代碼。"""


def chart_tag(title: str) -> tuple[str, Kind | None, list[str]]:
    """標題後面的圖表，例如 `{bar}`、`{pie：項目、小計}`。"""
    found = CHART_TAG.search(title)
    if not found:
        return title, None, []
    kind = next(one for one in KINDS if one == found[1])
    names = [name.strip() for name in re.split(r"[,，、]", found[2] or "") if name.strip()]
    return title[: found.start()] + title[found.end() :], kind, names


def pick(
    kind: Kind, header: Sequence[str], rows: Sequence[Sequence[Number | str]], names: Sequence[str]
) -> Chart:
    """從表格挑出要畫的欄。`names` 是指定的欄名：第一個是名稱，後面是數字；沒指定就自己判斷。"""
    rows = _data(rows)
    numeric = [x for x in range(len(header)) if x and _all_numbers(rows, x)]
    if names:
        unknown = [name for name in names if name not in header]
        if unknown:
            raise Unfit(f"表格沒有「{unknown[0]}」這一欄")
        label, *chosen = (header.index(name) for name in names)
        if wrong := [header[x] for x in chosen if not _all_numbers(rows, x)]:
            raise Unfit(f"「{wrong[0]}」不全是數字")
        chosen = chosen or [x for x in numeric if x != label][-1:]
    else:
        label, chosen = 0, _same_unit(rows, numeric)
    if kind == "pie" and not names:
        chosen = chosen[-1:]
    if not chosen:
        raise Unfit("圖表要有一欄名稱和至少一欄數字")
    if len(chosen) > (1 if kind == "pie" else MAX_SERIES):
        raise Unfit("圓餅圖只能畫一欄數字" if kind == "pie" else f"最多畫 {MAX_SERIES} 欄數字")
    if not 2 <= len(rows) <= _MOST[kind]:
        advice = "；小的可以合併成「其他」，或改用 {bar}" if kind == "pie" else ""
        raise Unfit(f"{{{kind}}} 要 2 到 {_MOST[kind]} 筆資料，現在有 {len(rows)} 筆{advice}")
    series = [Series(header[x], x, [_value(row, x) for row in rows]) for x in chosen]
    if kind == "pie" and any(value is None or value <= 0 for value in series[0].values):
        raise Unfit("圓餅圖的數字都要大於 0")
    labels = [_label(row[label]) if label < len(row) else "" for row in rows]
    shown = next((c.format for row in rows if isinstance(c := row[chosen[0]], Number)), None)
    return Chart(kind, labels, label, series, format_code(shown))


def _data(rows: Sequence[Sequence[Number | str]]) -> Sequence[Sequence[Number | str]]:
    """合計列和後面的不畫，不然最高的那條永遠是合計。"""
    for at, row in enumerate(rows):
        if row and isinstance(row[0], str) and TOTAL.fullmatch(row[0]):
            return rows[:at]
    return rows


def _all_numbers(rows: Sequence[Sequence[Number | str]], x: int) -> bool:
    cells = [row[x] for row in rows if x < len(row) and row[x] != ""]
    return bool(cells) and all(
        isinstance(cell, Number) and not (cell.format and cell.format.date) for cell in cells
    )


def _same_unit(rows: Sequence[Sequence[Number | str]], numeric: list[int]) -> list[int]:
    """單位一樣的欄一起畫；不一樣時（數量和金額）只畫最後一個不是百分比的，通常是小計。"""

    def unit(x: int) -> tuple[str, str]:
        cell = next(row[x] for row in rows if x < len(row) and row[x] != "")
        shown = cell.format if isinstance(cell, Number) and cell.format else Format()
        return shown.prefix, shown.suffix

    if len({unit(x) for x in numeric}) <= 1:
        return numeric
    return [x for x in numeric if unit(x)[1] != "%"][-1:]


def _value(row: Sequence[Number | str], x: int) -> float | None:
    cell = row[x] if x < len(row) else ""
    return cell.value if isinstance(cell, Number) else None


def _label(cell: Number | str) -> str:
    return display(cell) if isinstance(cell, Number) else cell


# ── XML ─────────────────────────────────────────────────────────────────────


class Look(NamedTuple):
    """六位色碼，或佈景主題的顏色名稱。"""

    colours: tuple[str, str, str]
    """主色、強調色、輔色；用完就用比較淺的同色系。"""
    text: str
    line: str
    background: str
    size: int


def chart_xml(
    chart: Chart,
    sheet: str,
    look: "Look",
    *,
    book: str = "",
) -> str:
    """`book` 是簡報裡內嵌的 Excel 檔的關聯；圖表在 Excel 裡時是空字串。"""
    colours, text, line, background, size = look
    fills = [_fill(one) for one in colours] + [_fill(one, lighter=True) for one in colours]
    horizontal = chart.kind == "bar" and (
        len(chart.labels) > _MANY or max(map(len, chart.labels)) > 10
    )
    labelled = chart.kind != "line" and (
        (len(chart.series) <= 2 and len(chart.labels) <= _MANY)
        or (horizontal and len(chart.series) == 1)
    )
    count = len(chart.labels)
    quoted = "'" + sheet.replace("'", "''") + "'"

    def area(column: int) -> str:
        name = column_name(column)
        return escape(f"{quoted}!${name}$2:${name}${count + 1}")

    names = "".join(
        f'<c:pt idx="{at}"><c:v>{escape(one)}</c:v></c:pt>' for at, one in enumerate(chart.labels)
    )
    category = (
        f"<c:cat><c:strRef><c:f>{area(chart.label_column)}</c:f><c:strCache>"
        f'<c:ptCount val="{count}"/>{names}</c:strCache></c:strRef></c:cat>'
    )
    straight = '<c:smooth val="0"/>' if chart.kind == "line" else ""
    series = ""
    for at, one in enumerate(chart.series):
        title = escape(f"{quoted}!${column_name(one.column)}$1")
        points = "".join(
            f'<c:pt idx="{n}"><c:v>{value!r}</c:v></c:pt>'
            for n, value in enumerate(one.values)
            if value is not None
        )
        looks = f"<c:spPr>{fills[at]}</c:spPr>"
        middle = '<c:invertIfNegative val="0"/>'
        if chart.kind == "line":
            looks = f'<c:spPr><a:ln w="34925" cap="rnd">{fills[at]}<a:round/></a:ln></c:spPr>'
            middle = '<c:marker><c:symbol val="none"/></c:marker>'
            if count <= 24:
                middle = '<c:marker><c:symbol val="circle"/><c:size val="7"/>'
                middle += f"<c:spPr>{fills[at]}</c:spPr></c:marker>"
        elif chart.kind == "pie":
            looks = ""
            middle = "".join(
                f'<c:dPt><c:idx val="{n}"/><c:bubble3D val="0"/><c:spPr>{fills[n]}<a:ln w="19050">'
                '<a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill></a:ln></c:spPr></c:dPt>'
                for n in range(count)
            )
        series += (
            f'<c:ser><c:idx val="{at}"/><c:order val="{at}"/><c:tx><c:strRef><c:f>{title}</c:f>'
            f'<c:strCache><c:ptCount val="1"/><c:pt idx="0"><c:v>{escape(one.name)}</c:v></c:pt>'
            f"</c:strCache></c:strRef></c:tx>{looks}{middle}{_labels(chart, labelled, text, size)}"
            f"{category}<c:val><c:numRef><c:f>{area(one.column)}</c:f><c:numCache>"
            f'<c:formatCode>{escape(chart.code)}</c:formatCode><c:ptCount val="{count}"/>{points}'
            f"</c:numCache></c:numRef></c:val>{straight}"
            "</c:ser>"
        )
    plot = _plot(chart, series, horizontal=horizontal)
    if chart.kind != "pie":
        plot += _axes(chart, text, line, size, horizontal=horizontal, values=not labelled)
    legend = ""
    if len(chart.series) > 1 or chart.kind == "pie":
        place = "r" if chart.kind == "pie" else "b"
        legend = f'<c:legend><c:legendPos val="{place}"/><c:overlay val="0"/>{_text(text, size)}'
        legend += "</c:legend>"
    linked = f'<c:externalData r:id="{book}"><c:autoUpdate val="0"/></c:externalData>'
    return (
        f'<c:chartSpace xmlns:c="{CHART}" xmlns:r="{OFFICE}" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<c:roundedCorners val="0"/><c:chart><c:autoTitleDeleted val="1"/><c:plotArea><c:layout/>'
        f'{plot}</c:plotArea>{legend}<c:plotVisOnly val="1"/><c:dispBlanksAs val="gap"/></c:chart>'
        f"<c:spPr>{_fill(background)}<a:ln><a:noFill/></a:ln></c:spPr>{_text(text, size)}"
        f"{linked if book else ''}</c:chartSpace>"
    )


def chart_frame(key: str) -> str:
    """放圖表的框；`key` 是關聯的名稱。"""
    return (
        f'<a:graphic><a:graphicData uri="{CHART}">'
        f'<c:chart xmlns:c="{CHART}" xmlns:r="{OFFICE}" r:id="{key}"/></a:graphicData></a:graphic>'
    )


def _plot(chart: Chart, series: str, *, horizontal: bool) -> str:
    if chart.kind == "pie":
        return f'<c:pieChart><c:varyColors val="1"/>{series}<c:firstSliceAng val="0"/></c:pieChart>'
    axes = '<c:axId val="1"/><c:axId val="2"/>'
    if chart.kind == "line":
        return (
            f'<c:lineChart><c:grouping val="standard"/><c:varyColors val="0"/>{series}'
            f'<c:marker val="1"/>{axes}</c:lineChart>'
        )
    return (
        f'<c:barChart><c:barDir val="{"bar" if horizontal else "col"}"/>'
        f'<c:grouping val="clustered"/><c:varyColors val="0"/>{series}<c:gapWidth val="60"/>'
        f"{axes}</c:barChart>"
    )


def _axes(chart: Chart, text: str, line: str, size: int, *, horizontal: bool, values: bool) -> str:
    """每條都標了數字時，數值軸和格線就不用畫。"""
    ruled = f'<c:spPr><a:ln w="9525">{_fill(line)}</a:ln></c:spPr>'
    ticks = '<c:majorTickMark val="none"/><c:minorTickMark val="none"/><c:tickLblPos val="low"/>'
    order = "maxMin" if horizontal else "minMax"
    grid = f"<c:majorGridlines>{ruled}</c:majorGridlines>" if values else ""
    return (
        f'<c:catAx><c:axId val="1"/><c:scaling><c:orientation val="{order}"/></c:scaling>'
        f'<c:delete val="0"/><c:axPos val="{"l" if horizontal else "b"}"/>'
        f'<c:numFmt formatCode="General" sourceLinked="0"/>{ticks}{ruled}{_text(text, size)}'
        '<c:crossAx val="2"/><c:crosses val="autoZero"/><c:auto val="0"/>'
        '<c:lblAlgn val="ctr"/><c:lblOffset val="100"/><c:noMultiLvlLbl val="1"/></c:catAx>'
        '<c:valAx><c:axId val="2"/><c:scaling><c:orientation val="minMax"/></c:scaling>'
        f'<c:delete val="{0 if values else 1}"/><c:axPos val="{"t" if horizontal else "l"}"/>{grid}'
        f'<c:numFmt formatCode={quoteattr(chart.code)} sourceLinked="0"/>{ticks}'
        f"<c:spPr><a:ln><a:noFill/></a:ln></c:spPr>{_text(text, size)}"
        '<c:crossAx val="1"/><c:crosses val="autoZero"/><c:crossBetween val="between"/></c:valAx>'
    )


def _labels(chart: Chart, labelled: bool, text: str, size: int) -> str:
    if not labelled:
        return ""
    pie = chart.kind == "pie"
    code = "0%" if pie else chart.code
    flags = {"LegendKey": 0, "Val": not pie, "CatName": 0, "SerName": 0, "Percent": pie}
    shown = "".join(f'<c:show{name} val="{int(on)}"/>' for name, on in flags.items())
    return (
        f'<c:dLbls><c:numFmt formatCode={quoteattr(code)} sourceLinked="0"/>'
        f"<c:spPr><a:noFill/><a:ln><a:noFill/></a:ln></c:spPr>{_text(text, size)}"
        f'<c:dLblPos val="outEnd"/>{shown}<c:showBubbleSize val="0"/></c:dLbls>'
    )


def _text(colour: str, size: int) -> str:
    return (
        f'<c:txPr><a:bodyPr/><a:p><a:pPr><a:defRPr sz="{size * 100}">{_fill(colour)}'
        '<a:latin typeface="Microsoft JhengHei"/><a:ea typeface="Microsoft JhengHei"/></a:defRPr>'
        "</a:pPr><a:endParaRPr/></a:p></c:txPr>"
    )


def _fill(colour: str, *, lighter: bool = False) -> str:
    """六位色碼，或佈景主題的顏色名稱。"""
    kind = "srgbClr" if re.fullmatch(r"[0-9A-F]{6}", colour) else "schemeClr"
    tint = '<a:lumMod val="50000"/><a:lumOff val="50000"/>' if lighter else ""
    return f'<a:solidFill><a:{kind} val="{colour}">{tint}</a:{kind}></a:solidFill>'
