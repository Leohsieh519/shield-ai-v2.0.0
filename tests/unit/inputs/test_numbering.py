"""Word 的自動編號（#446）。"""

import io
import zipfile

import pytest
from docx import Document

from shield_ai.inputs.files import to_input_file

_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _level(index: int, fmt: str, text: str, extra: str = "") -> str:
    return (
        f'<w:lvl w:ilvl="{index}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/>{extra}'
        f'<w:lvlText w:val="{text}"/></w:lvl>'
    )


def _num(number: int, abstract: int, override: str = "") -> str:
    return f'<w:num w:numId="{number}"><w:abstractNumId w:val="{abstract}"/>{override}</w:num>'


def _p(text: str, number: int | None = None, level: int = 0, style: str = "") -> str:
    properties = f'<w:pStyle w:val="{style}"/>' if style else ""
    if number is not None:
        properties += f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{number}"/></w:numPr>'
    run = f"<w:r><w:t>{text}</w:t></w:r>" if text else ""
    return f"<w:p><w:pPr>{properties}</w:pPr>{run}</w:p>"


def _read(body: str, numbering: str, styles: str = "") -> list[str]:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "x")
        archive.writestr(
            "word/document.xml", f"<w:document {_NS}><w:body>{body}</w:body></w:document>"
        )
        archive.writestr("word/numbering.xml", f"<w:numbering {_NS}>{numbering}</w:numbering>")
        archive.writestr("word/styles.xml", f"<w:styles {_NS}>{styles}</w:styles>")
    file = to_input_file(1, "a.docx", buffer.getvalue())
    assert file.note == ""
    return file.text.split("\n\n")[:-1]


def _abstract(*levels: str, number: int = 0) -> str:
    return f'<w:abstractNum w:abstractNumId="{number}">{"".join(levels)}</w:abstractNum>'


CONTRACT = _abstract(
    _level(0, "taiwaneseCountingThousand", "第%1條"),
    _level(1, "decimal", "%1.%2", "<w:isLgl/>"),
    _level(2, "upperLetter", "(%3)"),
)


def test_contract_articles_and_nested_levels() -> None:
    body = (
        _p("前言") + _p("定義", 1) + _p("甲方", 1, 1) + _p("子項", 1, 2) + _p("乙方", 1, 1)
        + _p("價金", 1) + _p("付款", 1, 1) + _p("子項", 1, 2)
    )  # fmt: skip
    assert _read(body, CONTRACT + _num(1, 0)) == [
        "前言", "第一條 定義", "1.1 甲方", "(A) 子項", "1.2 乙方", "第二條 價金", "2.1 付款",
        "(A) 子項",
    ]  # fmt: skip


def test_articles_that_continue_across_chapters() -> None:
    """法規常見：換章時條號接著數（`lvlRestart` 是 0）。"""
    chapters = _abstract(
        _level(0, "chineseCounting", "第%1章"),
        _level(1, "chineseCounting", "第%2條", '<w:lvlRestart w:val="0"/>'),
    )
    body = _p("總則", 1) + _p("目的", 1, 1) + _p("罰則", 1) + _p("罰款", 1, 1)
    assert _read(body, chapters + _num(1, 0)) == [
        "第一章 總則", "第一條 目的", "第二章 罰則", "第二條 罰款",
    ]  # fmt: skip


def test_lists_restart_or_continue_like_word() -> None:
    simple = _abstract(_level(0, "decimal", "%1."))
    restart = '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride>'
    numbering = simple + _num(1, 0) + _num(2, 0) + _num(3, 0, restart)
    body = _p("甲", 1) + _p("乙", 2) + _p("丙", 3) + _p("", 3) + _p("丁", 3) + _p("無", 0)
    # 2 和 1 共用設定，接著數；3 指定重新開始；空的段落也占一號
    assert _read(body, numbering) == ["1. 甲", "2. 乙", "1. 丙", "3. 丁", "無"]


def test_numbered_heading_styles() -> None:
    """編號跟著樣式走：段落本身沒有 `numPr`，層次看哪一層連結到這個樣式。"""
    numbering = _abstract(
        _level(0, "decimal", "%1", '<w:pStyle w:val="1"/>'),
        _level(1, "decimal", "%1.%2", '<w:pStyle w:val="2"/>'),
    ) + _num(7, 0)
    styles = "".join(
        f'<w:style w:type="paragraph" w:styleId="{n}"><w:name w:val="heading {n}"/>'
        '<w:pPr><w:numPr><w:numId w:val="7"/></w:numPr></w:pPr></w:style>'
        for n in (1, 2)
    )
    styles += '<w:style w:type="paragraph" w:styleId="x"><w:basedOn w:val="1"/></w:style>'
    body = _p("緒論", style="1") + _p("背景", style="2") + _p("方法", style="x")
    assert _read(body, numbering, styles) == ["## 1 緒論", "### 1.1 背景", "2 方法"]


@pytest.mark.parametrize(
    ("fmt", "start", "expected"),
    [
        ("taiwaneseCountingThousand", 10, "十"),
        ("taiwaneseCountingThousand", 21, "二十一"),
        ("taiwaneseCountingThousand", 105, "一百零五"),
        ("taiwaneseCountingThousand", 1010, "一千零一十"),
        ("ideographLegalTraditional", 12, "壹拾貳"),
        ("ideographTraditional", 3, "丙"),
        ("lowerRoman", 14, "xiv"),
        ("lowerLetter", 28, "bb"),
        ("upperRoman", 2_000_000_000, "2000000000"),
        ("decimalZero", 3, "03"),
        ("hebrew1", 3, "3"),  # 不認得的寫法
    ],
)
def test_number_formats(fmt: str, start: int, expected: str) -> None:
    override = f'<w:lvlOverride w:ilvl="0"><w:startOverride w:val="{start}"/></w:lvlOverride>'
    numbering = _abstract(_level(0, fmt, "%1、")) + _num(1, 0, override)
    assert _read(_p("甲", 1), numbering) == [f"{expected}、 甲"]


def test_word_builtin_list_styles() -> None:
    document = Document()
    document.add_paragraph("甲", style="List Number")
    document.add_paragraph("乙", style="List Number")
    document.add_paragraph("點", style="List Bullet")
    document.add_table(1, 1).cell(0, 0).paragraphs[0].style = "List Number"
    document.tables[0].cell(0, 0).paragraphs[0].add_run("格子")
    buffer = io.BytesIO()
    document.save(buffer)
    text = to_input_file(1, "a.docx", buffer.getvalue()).text
    assert text == "1. 甲\n\n2. 乙\n\n- 點\n\n3. 格子\n\n"
