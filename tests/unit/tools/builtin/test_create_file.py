"""create_file 測試：檔名、內容上限、產生的附件。"""

import pytest
from pydantic import ValidationError

from shield_ai.agent.events import FileProduced
from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.tools.base import Risk, ToolContext
from shield_ai.tools.builtin.create_file import (
    MAX_CONTENT_CHARS,
    CreateFileArgs,
    make_create_file,
)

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


@pytest.mark.parametrize("filename", ["data.csv", "main.py", "page.html", "notes_v2-final.txt"])
def test_accepts_common_text_files(filename: str) -> None:
    assert CreateFileArgs(filename=filename, content="x").filename == filename


def test_content_has_a_limit() -> None:
    CreateFileArgs(filename="a.txt", content="x" * MAX_CONTENT_CHARS)
    with pytest.raises(ValidationError):
        CreateFileArgs(filename="a.txt", content="x" * (MAX_CONTENT_CHARS + 1))
