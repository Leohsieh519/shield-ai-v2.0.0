"""Markdown 轉 PowerPoint（#711）：讀回 XML 與 bot 自己的讀取程式核對。"""

import io
import posixpath
import time
import zipfile
from xml.etree import ElementTree

import pytest

from shield_ai.inputs.office import extract
from shield_ai.tools.slides import MAX_SLIDES, PALETTES, Palette, to_pptx

A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
POINT = 12_700
TABLE = "| 分級 | 風速 |\n|---|---:|\n| 輕度 | 17.2 |\n| 中度 | 32.7 |"


def parts(markdown: str) -> dict[str, ElementTree.Element]:
    with zipfile.ZipFile(io.BytesIO(to_pptx(markdown))) as file:
        return {name: ElementTree.fromstring(file.read(name)) for name in file.namelist()}


def slides(markdown: str) -> list[ElementTree.Element]:
    found = parts(markdown)
    count = sum(name.startswith("ppt/slides/slide") for name in found)
    return [found[f"ppt/slides/slide{at}.xml"] for at in range(1, count + 1)]


def text(markdown: str) -> list[str]:
    return [chunk.strip() for chunk in extract("pptx", to_pptx(markdown), 1_000_000).chunks]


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


def test_palette_is_the_theme_of_the_file() -> None:
    """顏色寫在佈景主題，使用者可以在 PowerPoint 一次換掉整份。"""
    found = parts("# 標題 {forest}\n## 一\n- 內容")

    scheme = found["ppt/theme/theme1.xml"].find(f".//{A}accent1/{A}srgbClr")
    assert scheme is not None and scheme.get("val") == PALETTES["forest"].main
    assert not list(found["ppt/slides/slide2.xml"].iter(f"{A}srgbClr"))
    assert "forest" not in "".join(text("# 標題 {forest}"))


def _contrast(first: str, second: str) -> float:
    def light(color: str) -> float:
        parts = [int(color[at : at + 2], 16) / 255 for at in (0, 2, 4)]
        red, green, blue = (
            part / 12.92 if part <= 0.03928 else ((part + 0.055) / 1.055) ** 2.4 for part in parts
        )
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    high, low = sorted((light(first), light(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("palette", PALETTES.values(), ids=PALETTES)
def test_colours_are_readable(palette: Palette) -> None:
    """WCAG AA：一般文字 4.5，大字與圖形 3。"""
    for front, back in (
        (palette.text, palette.background),
        (palette.text, palette.soft),
        (palette.main, palette.background),
        (palette.main, palette.soft),
        (palette.background, palette.main),
        (palette.background, palette.dark),
        (palette.soft, palette.dark),
        (palette.mute, palette.background),
    ):
        assert _contrast(front, back) >= 4.5, (front, back)
    assert _contrast(palette.accent, palette.background) >= 3
    assert _contrast(palette.background, palette.accent) >= 3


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
