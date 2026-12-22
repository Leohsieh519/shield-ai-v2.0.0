"""create_file 測試：檔名、內容上限、產生的附件。"""

import re

import pytest
from pydantic import ValidationError

from shield_ai.agent.events import FileProduced
from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.skills import BUILTIN_DIR, load_skills
from shield_ai.tools.base import Risk, ToolContext
from shield_ai.tools.builtin.create_file import (
    MAX_CONTENT_CHARS,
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
        for n in re.findall(r"`([^`\s]+\.md)`", skill.body)
    ]
    assert names
    for name in names:
        CreateFileArgs(filename=name, content="x")
