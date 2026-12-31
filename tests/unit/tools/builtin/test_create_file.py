"""create_file 測試：檔名、內容上限、產生的附件。"""

import io
import re
from typing import Any

import docx
import openpyxl
import pytest
from pydantic import ValidationError

from shield_ai.agent.events import FileProduced
from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.inputs.office import extract
from shield_ai.skills import BUILTIN_DIR, load_skills
from shield_ai.tools.base import Risk, ToolContext, ToolSpec
from shield_ai.tools.builtin.create_file import (
    MAX_CONTENT_CHARS,
    MAX_DRAFTS,
    CreateFileArgs,
    make_create_file,
)
from shield_ai.tools.registry import SKILL_TOOL_NAMES

CTX = ToolContext(session_id="s1", user=UserRef(id=1, display_name="u"), scope=Scope(channel_id=2))


async def test_produces_the_file_without_echoing_content() -> None:
    spec = make_create_file()
    assert spec.name == "create_file" and spec.risk is Risk.WRITE
    result = await spec.func(CreateFileArgs(filename="report.md", content="# 標題"), CTX)
    assert not result.is_error
    assert result.files == (FileProduced("report.md", data="# 標題".encode()),)
    assert "report.md" in result.content and "# 標題" not in result.content


@pytest.mark.parametrize(
    "filename",
    [
        "../etc/passwd.txt",
        "a/b.md",
        "run.exe",
        "run.sh",
        "run.bat",
        "noext",
        ".hidden.md",
        "報告.md",
        "a b.md",
        "x" * 70 + ".md",
    ],
)
def test_rejects_unsafe_or_unknown_filenames(filename: str) -> None:
    with pytest.raises(ValidationError):
        CreateFileArgs(filename=filename, content="x")


@pytest.mark.parametrize(
    "filename", ["data.csv", "main.py", "page.html", "notes_v2-final.txt", "Main.java", "a.cpp"]
)
def test_accepts_common_text_files(filename: str) -> None:
    assert CreateFileArgs(filename=filename, content="x").filename == filename


def test_content_has_a_limit() -> None:
    CreateFileArgs(filename="a.txt", content="x" * MAX_CONTENT_CHARS)
    with pytest.raises(ValidationError):
        CreateFileArgs(filename="a.txt", content="x" * (MAX_CONTENT_CHARS + 1))


@pytest.mark.parametrize("filename", ["data.csv", "data.tsv"])
@pytest.mark.parametrize("content", ["城市,氣溫\n臺北,25", "\ufeff城市,氣溫\n臺北,25"])
async def test_spreadsheet_files_start_with_one_bom_for_excel(filename: str, content: str) -> None:
    """沒有 BOM 時中文版 Excel 會當成 Big5，中文變亂碼。"""
    result = await make_create_file().func(CreateFileArgs(filename=filename, content=content), CTX)
    assert result.files[0].data == b"\xef\xbb\xbf" + "城市,氣溫\n臺北,25".encode()


def test_builtin_skill_examples_are_accepted() -> None:
    # Skill 裡舉例的檔名照著用，不能被拒絕（#426）
    names = [
        n
        for skill in load_skills(BUILTIN_DIR, SKILL_TOOL_NAMES)
        for n in re.findall(r"`([^`\s]+\.(?:md|docx|xlsx|pptx))`", skill.body)
    ]
    assert names
    for name in names:
        CreateFileArgs(filename=name, content="x")


async def _append(spec: ToolSpec, content: str, *, first: bool = False, session: str = "s") -> Any:
    args = CreateFileArgs(filename="report.md", content=content, append=not first)
    return await spec.func(args, ToolContext(session, UserRef(1, "u"), Scope(channel_id=1)))


async def test_append_returns_the_whole_file_so_far() -> None:
    """分段寫長報告：每一段都交出目前為止的整份，寫到一半停掉也有檔案（#597）。"""
    spec = make_create_file()
    first = await _append(spec, "# 摘要", first=True)
    second = await _append(spec, "## 第一節\n")
    third = await _append(spec, "## 第二節")
    assert [r.files[0].data.decode() for r in (first, second, third)] == [
        "# 摘要",
        "# 摘要\n## 第一節\n",
        "# 摘要\n## 第一節\n## 第二節",
    ]
    assert {r.files[0].name for r in (first, second, third)} == {"report.md"}


async def test_append_needs_a_file_from_the_same_session() -> None:
    spec = make_create_file()
    await _append(spec, "別人的內容", first=True, session="other")
    result = await _append(spec, "接著寫")
    assert result.is_error and not result.files and "別人的內容" not in result.content


async def test_append_over_the_limit_keeps_the_file() -> None:
    spec = make_create_file()
    await _append(spec, "a" * MAX_CONTENT_CHARS, first=True)
    assert (await _append(spec, "b")).is_error
    await _append(spec, "短的", first=True)  # 重新建立會取代整份
    assert (await _append(spec, "接著")).files[0].data.decode() == "短的\n接著"


async def test_only_recent_files_are_kept_in_memory() -> None:
    spec = make_create_file()
    for i in range(MAX_DRAFTS + 1):
        await _append(spec, "x", first=True, session=str(i))
    assert (await _append(spec, "y", session="0")).is_error
    assert not (await _append(spec, "y", session="1")).is_error


async def test_replace_changes_only_one_passage() -> None:
    """檢查後只改錯的那一句，不用整份重寫（#617）。"""
    spec = make_create_file()

    async def write(content: str, **kw: Any) -> Any:
        return await spec.func(CreateFileArgs(filename="r.md", content=content, **kw), CTX)

    assert (await write("新的", replace="舊的")).is_error  # 還沒建立
    await write("# 標題\n在位最久的是甲。\n重複。重複。")
    fixed = await write("在位最久的是乙。", replace="在位最久的是甲。")
    assert fixed.files[0].data == "# 標題\n在位最久的是乙。\n重複。重複。".encode()
    for missing in ("不存在", "重複。"):  # 找不到或不只一處：不改，也說明原因
        failed = await write("x", replace=missing)
        assert failed.is_error and not failed.files
    assert (await write("結尾", append=True)).files[0].data == (
        "# 標題\n在位最久的是乙。\n重複。重複。\n結尾".encode()
    )


async def test_word_files_are_converted_but_reviewed_as_markdown() -> None:
    """`.docx` 是壓縮檔，審查看的是轉換前的 Markdown；接著寫與修改也是改 Markdown（#698）。"""
    spec = make_create_file()

    async def write(content: str, **kw: Any) -> Any:
        return await spec.func(CreateFileArgs(filename="r.docx", content=content, **kw), CTX)

    await write("# 標題\n\n第一段")
    await write("- **重點**", append=True)
    result = await write("改過的一段", replace="第一段")

    (file,) = result.files
    assert file.source == "# 標題\n\n改過的一段\n- **重點**"
    paragraphs = docx.Document(io.BytesIO(file.data)).paragraphs
    assert [p.text for p in paragraphs] == ["標題", "改過的一段", "重點"]


async def test_excel_files_report_the_results_and_are_reviewed_as_markdown() -> None:
    """模型在回答裡要用檔案裡的數字，不能自己心算（#711）。"""
    spec = make_create_file()

    async def write(content: str, **kw: Any) -> Any:
        return await spec.func(CreateFileArgs(filename="r.xlsx", content=content, **kw), CTX)

    await write("# 支出\n| 項目 | 金額 |\n|---|---|\n| 便當 | NT$95 |")
    result = await write("| 車票 | NT$750 |\n| 合計 | =SUM(B2:B3) |", append=True)

    assert "支出!B4 = NT$845" in result.content
    (file,) = result.files
    assert file.source.endswith("| 合計 | =SUM(B2:B3) |")
    book = openpyxl.load_workbook(io.BytesIO(file.data), data_only=True)
    assert book["支出"]["B4"].value == 845


async def test_a_bad_excel_formula_can_be_fixed_without_rewriting() -> None:
    spec = make_create_file()

    async def write(content: str, **kw: Any) -> Any:
        return await spec.func(CreateFileArgs(filename="r.xlsx", content=content, **kw), CTX)

    failed = await write("# 表\n| a |\n|---|\n| 2 |\n| =VLOOKUP(A2,B:C,1) |")
    assert failed.is_error and not failed.files
    assert "表!A3" in failed.content and "replace" in failed.content

    fixed = await write("=A2*3", replace="=VLOOKUP(A2,B:C,1)")
    assert not fixed.is_error and "表!A3 = 6" in fixed.content


async def test_slides_are_reviewed_as_markdown_and_can_be_fixed() -> None:
    spec = make_create_file()

    async def write(content: str, **kw: Any) -> Any:
        return await spec.func(CreateFileArgs(filename="r.pptx", content=content, **kw), CTX)

    failed = await write("# 颱風 {blue}\n## 三個條件\n- 溫暖的海水")
    assert failed.is_error and not failed.files and "ocean" in failed.content

    result = await write("{ocean}", replace="{blue}")
    (file,) = result.files
    assert file.source == "# 颱風 {ocean}\n## 三個條件\n- 溫暖的海水"
    assert "溫暖的海水" in extract("pptx", file.data, 1000).chunks[1]

    worse = await write("## 三個條件 {steps}", replace="## 三個條件")
    assert worse.files and "用不了 {steps}" in worse.content


async def test_text_files_have_no_separate_source() -> None:
    result = await make_create_file().func(CreateFileArgs(filename="r.md", content="# 標題"), CTX)
    assert result.files[0].source is None
