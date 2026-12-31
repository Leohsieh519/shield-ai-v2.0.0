"""Markdown 轉 PowerPoint（#711）：讀回 XML 與 bot 自己的讀取程式核對。"""

import io
import posixpath
import time
import zipfile
from xml.etree import ElementTree

import openpyxl
import pytest

from shield_ai.inputs.office import extract
from shield_ai.tools.palette import PALETTES
from shield_ai.tools.slides import MAX_SLIDES, to_pptx

A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
POINT = 12_700
TABLE = "| 分級 | 風速 |\n|---|---:|\n| 輕度 | 17.2 |\n| 中度 | 32.7 |"


def parts(markdown: str) -> dict[str, ElementTree.Element]:
    with zipfile.ZipFile(io.BytesIO(to_pptx(markdown).data)) as file:
        return {name: ElementTree.fromstring(file.read(name)) for name in file.namelist()}


def slides(markdown: str) -> list[ElementTree.Element]:
    found = parts(markdown)
    count = sum(name.startswith("ppt/slides/slide") for name in found)
    return [found[f"ppt/slides/slide{at}.xml"] for at in range(1, count + 1)]


def text(markdown: str) -> list[str]:
    return [chunk.strip() for chunk in extract("pptx", to_pptx(markdown).data, 1_000_000).chunks]


def sizes(slide: ElementTree.Element) -> set[int]:
    return {int(run.get("sz", "0")) // 100 for run in slide.iter(f"{A}rPr")}


def test_headings_become_slides() -> None:
    markdown = (
        "# 認識颱風\n給國中生\n\n# 成因\n\n---\n## 三個條件\n- **溫暖**的海水\n  - 26.5 度\n"
        f"1. 第一\n\n## 分級\n{TABLE}\n\n# 謝謝"
    )

    assert text(markdown) == [
        "〔投影片 1〕\n標題：認識颱風\n給國中生",
        "〔投影片 2〕\n標題：成因",
        "〔投影片 3〕\n標題：三個條件\n溫暖的海水\n26.5 度\n1.\t第一",
        "〔投影片 4〕\n標題：分級\n分級 | 風速\n輕度 | 17.2\n中度 | 32.7",
        "〔投影片 5〕\n標題：謝謝",
    ]


def test_every_part_is_declared_and_linked() -> None:
    """少宣告一個部分，或關聯指到不存在的檔案，PowerPoint 會說檔案損毀。"""
    found = parts(f"# 封面\n## 一\n{TABLE}\n\n[網站](https://example.com/a?b=1&c=2)")
    declared = {
        one.get("PartName", "").lstrip("/")
        for one in found["[Content_Types].xml"]
        if one.tag.endswith("Override")
    }
    assert declared == {name for name in found if name.endswith(".xml") and "[" not in name}
    for name, root in found.items():
        if not name.endswith(".rels"):
            continue
        folder = posixpath.dirname(posixpath.dirname(name))
        for link in root:
            target = link.get("Target", "")
            if link.get("TargetMode") == "External":
                assert target == "https://example.com/a?b=1&c=2"
            else:
                assert posixpath.normpath(posixpath.join(folder, target)) in found
    for slide in slides(f"# 封面\n## 一\n字\n\n{TABLE}\n\n字"):
        ids = [shape.get("id") for shape in slide.iter(f"{P}cNvPr")]
        assert len(ids) == len(set(ids))


def _frames(page: ElementTree.Element) -> list[tuple[float, float, float]]:
    """每個文字方塊與表格：（上緣, 高度, 右緣）。"""
    found = []
    for frame in [*page.iter(f"{A}xfrm"), *page.iter(f"{P}xfrm")]:
        offset, extent = frame.find(f"{A}off"), frame.find(f"{A}ext")
        assert offset is not None and extent is not None
        x, y = (int(offset.get(key, "0")) / POINT for key in "xy")
        width, height = (int(extent.get(key, "0")) / POINT for key in ("cx", "cy"))
        found.append((y, height, x + width))
    return found


@pytest.mark.parametrize(
    "body",
    [
        "\n".join(f"- 第 {at} 點，" + "說明" * (at % 30) for at in range(60)),
        "這一段很長，沒有分段。" * 200,
        "沒有標點" * 400,
        "supercalifragilistic " * 200,
        "| 編號 | 說明 |\n|---|---|\n"
        + "\n".join(f"| {at} | {'內容' * (at % 40)} |" for at in range(80)),
        f"開頭\n{TABLE}\n中間\n\n{TABLE}\n結尾\n" + "- 項目\n" * 30,
    ],
)
def test_nothing_goes_past_the_page(body: str) -> None:
    pages = slides(f"## 標題\n{body}")

    assert len(pages) > 1
    for page in pages:
        bottom = 0.0
        for top, height, right in sorted(_frames(page)):
            assert top >= bottom - 0.01  # 不重疊
            bottom = top + height
            assert right <= 900.01
        assert bottom <= 492.01  # 頁尾在下面


def test_long_content_continues_on_the_next_slide() -> None:
    rows = "\n".join(f"| {at} | 內容 |" for at in range(1, 31))

    pages = text(f"## 名單\n| 編號 | 說明 |\n|---|---|\n{rows}")

    assert [page.split("\n")[1:3] for page in pages] == [
        [f"標題：名單（{at}/{len(pages)}）", "編號 | 說明"] for at in range(1, len(pages) + 1)
    ]
    assert sum(page.count("內容") for page in pages) == 30


def test_text_shrinks_before_it_continues() -> None:
    few, many = (slides("## 標題\n" + "- 一點內容\n" * count)[0] for count in (3, 10))

    assert 24 in sizes(few)
    assert 24 not in sizes(many) and min(sizes(many) - {11}) >= 18


def test_long_cover_text_moves_to_its_own_slide() -> None:
    pages = text("# 報告\n" + "很長的前言。" * 80)

    assert pages[0] == "〔投影片 1〕\n標題：報告"
    assert "很長的前言。" in pages[1]


def test_inline_marks_and_links() -> None:
    page = slides("## 標題\n**粗** *斜* ~~刪~~ [壞的](http://[x) `<b>` https://example.com")[0]
    runs = {
        (run.findtext(f"{A}t") or "").strip(): run.find(f"{A}rPr") for run in page.iter(f"{A}r")
    }

    def flag(name: str, key: str) -> str | None:
        found = runs[name]
        assert found is not None
        return found.get(key)

    assert (flag("粗", "b"), flag("斜", "i"), flag("刪", "strike")) == ("1", "1", "sngStrike")
    linked = [
        name
        for name, run in runs.items()
        if run is not None and run.find(f"{A}hlinkClick") is not None
    ]
    assert "<b>" in runs
    assert linked == ["https://example.com"]  # 格式錯誤的網址只留文字


def test_code_blocks_are_not_headings() -> None:
    markdown = "## 指令\n```\n# 註解\na = b * c * d\n- x\n```\n結尾"

    assert text(markdown) == ["〔投影片 1〕\n標題：指令\n# 註解\na = b * c * d\n- x\n結尾"]


def test_custom_colours() -> None:
    deck = to_pptx("# 標題 {#FFD400}\n## 一\n- 內容")

    assert "#FFD400 太淺" in deck.advice[0]
    assert extract("pptx", deck.data, 100).chunks[0].strip() == "〔投影片 1〕\n標題：標題"
    scheme = parts("# 標題 {#7a2e2e}")["ppt/theme/theme1.xml"].find(f".//{A}accent1/{A}srgbClr")
    assert scheme is not None and scheme.get("val") == "7A2E2E"


def test_palette_is_the_theme_of_the_file() -> None:
    """顏色寫在佈景主題，使用者可以在 PowerPoint 一次換掉整份。"""
    found = parts("# 標題 {forest}\n## 一\n- 內容")

    scheme = found["ppt/theme/theme1.xml"].find(f".//{A}accent1/{A}srgbClr")
    assert scheme is not None and scheme.get("val") == PALETTES["forest"].main
    assert not list(found["ppt/slides/slide2.xml"].iter(f"{A}srgbClr"))
    assert "forest" not in "".join(text("# 標題 {forest}"))


@pytest.mark.parametrize(
    ("markdown", "reason"),
    [
        ("", "至少要有一個標題"),
        ("只有文字", "至少要有一個標題"),
        ("# 標題 {pink}", "沒有「pink」這套配色，可以用 ocean"),
        (f"## {'很長' * 40}", "太長"),
        ("## 一\n" * (MAX_SLIDES + 1), "最多"),
        ("## 一\n|" + "a|" * 13 + "\n|" + "-|" * 13, "最多 12 欄"),
        (f"## 一\n| a | b |\n|---|---|\n| {'字' * 1500} | b |", "一頁放不下"),
    ],
)
def test_problems_are_explained(markdown: str, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        to_pptx(markdown)


def test_a_large_deck_is_quick() -> None:
    page = "## 標題\n" + "- **重點**：一段說明文字，大約這麼長，再多一點點\n" * 8 + "\n"

    started = time.perf_counter()
    to_pptx("# 封面\n" + page * (MAX_SLIDES - 1))

    assert time.perf_counter() - started < 3


POINTS = [
    "- **溫暖的海水**：提供水氣",
    "- 地轉偏向力：讓空氣旋轉",
    "- **高空風穩定：** 結構不會散",
]


def shapes(slide: ElementTree.Element) -> list[str]:
    return [shape.get("prst", "") for shape in slide.iter(f"{A}prstGeom")]


@pytest.mark.parametrize(
    ("body", "geometry", "count"),
    [
        ("\n".join(POINTS), "roundRect", 3),
        ("1. 生成：水氣上升\n2. 發展：旋轉變快", "ellipse", 2),
        ("- 3 天：食物份量\n- 26.5°C：海水溫度", "roundRect", 2),
    ],
)
def test_layout_follows_the_content(body: str, geometry: str, count: int) -> None:
    """模型沒有標版面時，由內容判斷；`{bullets}` 可以指定用條列。"""
    assert shapes(slides(f"## 標題\n{body}")[0]).count(geometry) == count
    assert geometry not in shapes(slides(f"## 標題 {{bullets}}\n{body}")[0])
    assert text(f"## 標題 {{bullets}}\n{body}")[0].startswith("〔投影片 1〕\n標題：標題\n")


def test_plain_lists_stay_bullets() -> None:
    for body in ("- 蘋果\n- 香蕉", "- 只有一項：說明", "1. 第一\n2. 第二", "文字\n- a：b\n- c：d"):
        assert set(shapes(slides(f"## 標題\n{body}")[0])) == {"rect"}


def test_layouts_keep_all_the_text() -> None:
    cards = text("## 條件\n" + "\n".join(POINTS) + "\n  - 補充\n\n資料來源：[氣象署](https://a.tw)")
    numbers = text("## 數字 {stats}\n- 3 天：食物\n- 5 公升：水")
    compare = text("## 不同 {compare}\n### 之前\n- 清水溝\n### 當天\n- 待在室內\n- 看警報")

    assert cards == [
        "〔投影片 1〕\n標題：條件\n溫暖的海水\n提供水氣\n地轉偏向力\n讓空氣旋轉\n"
        "高空風穩定\n結構不會散\n補充\n資料來源：氣象署"
    ]
    assert numbers == ["〔投影片 1〕\n標題：數字\n3 天\n食物\n5 公升\n水"]
    assert compare == ["〔投影片 1〕\n標題：不同\n之前\n清水溝\n當天\n待在室內\n看警報"]


@pytest.mark.parametrize("name", ["cards", "steps", "stats", "compare"])
@pytest.mark.parametrize("count", range(1, 8))
@pytest.mark.parametrize("length", [2, 30, 90, 400])
def test_layouts_never_go_past_the_page(name: str, count: int, length: int) -> None:
    item = "### {0}\n- {1}" if name == "compare" else "- {0} 個：{1}"
    body = "\n".join(item.format(at, "說明" * (length // 2)) for at in range(1, count + 1))

    for page in slides(f"## 標題 {{{name}}}\n{body}\n\n資料來源：某處"):
        for top, height, right in _frames(page):
            assert top >= 112 and top + height <= 492.01 and right <= 900.01


@pytest.mark.parametrize(
    ("markdown", "reason"),
    [
        ("## 階段 {steps}\n" + "- 一：二\n" * 7, "第 1 張用不了 {steps}，改成條列：要 2 到 5 項"),
        ("## 表 {cards}\n" + TABLE, "不能有表格"),
        ("## 數字 {stats}\n- 這是一段很長很長而且沒有數字的說明文字：對", "很短的數字"),
        ("## 比較 {compare}\n- 一\n- 二", "###"),
        ("## 流程 {timeline}\n- 一", "沒有 {timeline} 版面，可以用 cards"),
        ("## 名單\n" + "- 名字\n" * 40, "放不下，分成"),
        ("## 一\n- a\n" * 5, "第 1 到 5 張都是 bullets 版面"),
        ("# 封面\n" + "## 一\n1. a：b\n2. c：d\n" * 4 + "# 完", "第 2 到 5 張都是 steps 版面"),
    ],
)
def test_advice_for_the_model(markdown: str, reason: str) -> None:
    """檔案照樣做得出來，但告訴模型哪一張可以更好。"""
    deck = to_pptx(markdown)

    assert len(deck.advice) == 1 and reason in deck.advice[0]
    assert "{" not in extract("pptx", deck.data, 1000).chunks[0]


def test_good_decks_get_no_advice() -> None:
    markdown = f"# 封面 {{warm}}\n## 一\n{TABLE}\n## 二\n" + "\n".join(POINTS) + "\n# 謝謝 {{end}}"

    assert to_pptx(markdown).advice == ()


QUARTERS = "| 季度 | 今年 |\n|---|---|\n| Q1 | 150 |\n| Q2 | 160 |"


def test_chart_on_a_slide() -> None:
    deck = to_pptx(f"# 封面\n## 今年成長 {{bar}}\n{QUARTERS}\n\n- 每季都進步\n\n資料來源：財報")

    assert deck.advice == ()
    with zipfile.ZipFile(io.BytesIO(deck.data)) as file:
        names = file.namelist()
        chart = ElementTree.fromstring(file.read("ppt/charts/chart1.xml"))
        assert b'Extension="xlsx"' in file.read("[Content_Types].xml")
        assert b"../charts/chart1.xml" in file.read("ppt/slides/_rels/slide2.xml.rels")
        # 在 PowerPoint 按「編輯資料」會打開內嵌的 Excel 檔
        workbook = file.read("ppt/embeddings/data1.xlsx")
    assert "ppt/charts/_rels/chart1.xml.rels" in names
    assert any(one.tag.endswith("}externalData") for one in chart)
    sheet = openpyxl.load_workbook(io.BytesIO(workbook))["資料"]
    assert [[cell.value for cell in row] for row in sheet.iter_rows()] == [
        ["季度", "今年"],
        ["Q1", 150],
        ["Q2", 160],
    ]
    text = extract("pptx", deck.data, 1000).chunks[1]
    assert "標題：今年成長" in text and "每季都進步" in text and "資料來源" in text


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("- 沒有表格", "要有一個表格"),
        (f"{QUARTERS}\n\n文字\n\n{QUARTERS}", "只能有一個"),
        (f"### 小標題\n{QUARTERS}", "不能有小標題"),
        (f"{QUARTERS}\n" + "- 這一點寫得非常非常長，右邊的空間根本放不下\n" * 9, "重點太多"),
        (f"{QUARTERS}\n\n" + "這一段文字很長，圖表會被擠得很小。\n\n" * 12, "文字太多"),
    ],
)
def test_chart_that_does_not_fit(content: str, reason: str) -> None:
    deck = to_pptx(f"# 封面\n## 標題 {{line}}\n{content}")

    assert reason in deck.advice[0] and "畫不了 {line}，改用一般的排法" in deck.advice[0]
