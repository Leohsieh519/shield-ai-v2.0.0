"""Markdown 轉 Word（#698）：用 `python-docx` 與 bot 自己的讀取程式讀回來核對。"""

import io
import time
import zipfile
from xml.etree import ElementTree

import docx
import pytest
from docx.document import Document
from docx.text.paragraph import Paragraph

from shield_ai.inputs.office import extract
from shield_ai.tools.word import to_docx

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def opened(markdown: str) -> Document:
    return docx.Document(io.BytesIO(to_docx(markdown)))


def lines(markdown: str) -> list[tuple[str, str]]:
    return [(p.style.name if p.style else "", p.text) for p in opened(markdown).paragraphs]


def part(markdown: str, name: str) -> ElementTree.Element:
    with zipfile.ZipFile(io.BytesIO(to_docx(markdown))) as file:
        return ElementTree.fromstring(file.read(name))


def read(markdown: str) -> str:
    """bot 自己讀回來的文字：清單的編號會算出來。"""
    return "\n".join(extract("docx", to_docx(markdown), 100_000).chunks)


def test_headings_paragraphs_quotes_and_code() -> None:
    markdown = (
        "# 標題\n\n第一段\n第二段\n\n##### 很小的標題 ##\n> 引用\n\n"
        "```py\n# 註解\n  x = 1\n```\n後面"
    )

    assert lines(markdown) == [
        ("Heading 1", "標題"),
        ("Normal", "第一段"),
        ("Normal", "第二段"),
        ("Heading 4", "很小的標題"),
        ("Quote", "引用"),
        ("Code", "# 註解"),
        ("Code", "  x = 1"),
        ("Normal", "後面"),
    ]


def styled(paragraph: Paragraph) -> list[tuple[str, str]]:
    names = {"b": "bold", "i": "italic"}
    return [
        (run.text, "".join(k for k, name in names.items() if getattr(run, name)))
        for run in paragraph.runs
    ]


def test_bold_and_italic() -> None:
    (paragraph,) = opened("一**粗*斜*體**二***都有***三 __粗__ _斜_").paragraphs

    assert styled(paragraph) == [
        ("一", ""),
        ("粗", "b"),
        ("斜", "bi"),
        ("體", "b"),
        ("二", ""),
        ("都有", "bi"),
        ("三 ", ""),
        ("粗", "b"),
        (" ", ""),
        ("斜", "i"),
    ]


@pytest.mark.parametrize(
    "text",
    [
        "2 * 3 * 4",
        "snake_case_name",
        "沒有配對的 **星號",
        "a < b & c > d",
        "[不是連結](javascript:x)",
    ],
)
def test_ordinary_symbols_stay_as_text(text: str) -> None:
    (paragraph,) = opened(text).paragraphs

    assert paragraph.text == text
    assert not any(run.bold or run.italic for run in paragraph.runs)


def test_escapes_and_code_are_not_formatted() -> None:
    (paragraph,) = opened(r"\*不是斜體\* `**原樣**`").paragraphs

    assert paragraph.text == "*不是斜體* **原樣**"
    assert not any(run.bold or run.italic for run in paragraph.runs)


def test_links() -> None:
    markdown = (
        "（[百科](https://example.com/wiki/A_(B)?a=1&b=2)）見 https://example.org/x_y_z。"
        "壞的 [網址](https://example.com:abc/)"
    )
    (paragraph,) = opened(markdown).paragraphs

    assert [(link.text, link.address) for link in paragraph.hyperlinks] == [
        ("百科", "https://example.com/wiki/A_(B)?a=1&b=2"),
        ("https://example.org/x_y_z", "https://example.org/x_y_z"),
    ]
    assert paragraph.text.endswith("壞的 [網址](https://example.com:abc/)")


def test_each_numbered_list_starts_where_it_says() -> None:
    markdown = "1. 甲\n2. 乙\n   - 細項\n3. 丙\n\n另一個：\n\n1. 丁\n2. 戊\n\n中斷\n\n3. 己"

    text = read(markdown)

    for item in ("1. 甲", "2. 乙", "3. 丙", "1. 丁", "2. 戊", "3. 己"):
        assert item in text
    assert "4." not in text


def test_nested_numbers_restart_under_each_item() -> None:
    text = read("- 甲\n    1. 一\n    2. 二\n- 乙\n    1. 三")

    assert "1. 一" in text
    assert "2. 二" in text
    assert "1. 三" in text


def test_tables() -> None:
    markdown = "前面\n\n| 名稱 | 說明 |\n|:--|--:|\n| **甲** | a \\| b |\n| 乙<br>丙 |\n\n後面"
    document = opened(markdown)
    (table,) = document.tables

    assert [[cell.text for cell in row.cells] for row in table.rows] == [
        ["名稱", "說明"],
        ["甲", "a | b"],
        ["乙\n丙", ""],
    ]
    assert all(run.bold for cell in table.rows[0].cells for run in cell.paragraphs[0].runs)
    borders = part(markdown, "word/document.xml").find(f".//{W}tblPr/{W}tblBorders")
    assert borders is not None
    assert len(borders) == 6
    assert [p.text for p in document.paragraphs] == ["前面", "", "後面"]


def test_a_pipe_in_a_sentence_is_not_a_table() -> None:
    document = opened("甲 | 乙\n---\n丙")

    assert not document.tables


def test_characters_word_cannot_open_are_removed() -> None:
    (paragraph,) = opened("甲\x00\x0b乙\ud800丙\ufffe😀").paragraphs

    assert paragraph.text == "甲乙丙😀"


def test_empty_document_opens() -> None:
    assert opened("").paragraphs == []


@pytest.mark.parametrize(
    "piece", ["**a ", "[a", "*a ", "_a ", "`", "https://a(", "| ", "~~a ", "\\"]
)
def test_unmatched_symbols_do_not_take_forever(piece: str) -> None:
    started = time.perf_counter()

    to_docx((piece * 100_000)[:100_000])

    assert time.perf_counter() - started < 5
