"""`create_file`：產生文字類檔案，附在回答上（docs/06-skills-extensions-tools.md §2.1）。

檔案直接附在 Discord 訊息上，不在主機長期保存（09 §2）。內容和回答一樣要經過輸出審查，
由 Agent 主迴圈處理（`ToolResult.files`）。
"""

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from shield_ai.agent.events import FileProduced
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

EXTENSIONS = (
    "txt",
    "md",
    "csv",
    "tsv",
    "json",
    "yaml",
    "yml",
    "xml",
    "html",
    "css",
    "js",
    "ts",
    "py",
    "sql",
)
MAX_CONTENT_CHARS = 100_000
"""內容上限：模型一次輸出本來就寫不了更長，也避免審查送出過大的內容。"""

_NAME_PATTERN = rf"^[A-Za-z0-9][A-Za-z0-9_\-.]{{0,59}}\.({'|'.join(EXTENSIONS)})$"


class CreateFileArgs(BaseModel):
    filename: str = Field(
        description=(
            "File name: letters, digits, underscore, hyphen and dot only, e.g. report.md, "
            f"data.csv. Allowed extensions: {', '.join(EXTENSIONS)}"
        ),
        pattern=_NAME_PATTERN,
    )
    content: str = Field(description="Full file content (UTF-8 text)", max_length=MAX_CONTENT_CHARS)


def make_create_file() -> ToolSpec:
    async def run(args: CreateFileArgs, ctx: ToolContext) -> ToolResult:
        data = args.content.encode()
        file = FileProduced(args.filename, data=data)
        return ToolResult(
            f"已產生 {args.filename}（{len(data):,} 位元組），會附在回答上。"
            "回答裡不用再貼一次全文。",
            files=(file,),
        )

    return ToolSpec(
        name="create_file",
        description="Attach a text file (code, report, table...) to the answer.",
        when_to_use=(
            "the user wants a file to download, or the content is long code, data or a report "
            "better delivered as a file."
        ),
        when_not_to_use="short answers that fit in the message. Images: use image_gen.",
        examples=(
            ToolExample(
                "「把這份名單整理成 CSV 給我」",
                {"filename": "members.csv", "content": "姓名,電話\n..."},
            ),
        ),
        args_model=CreateFileArgs,
        func=run,
        risk=Risk.WRITE,
        flag="tools.create_file",
        timeout_s=5,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_create_file()
