"""`create_file`：產生文字類檔案，附在回答上（docs/06-skills-extensions-tools.md §2.1）。

檔案直接附在 Discord 訊息上，不在主機長期保存（09 §2）。內容和回答一樣要經過輸出審查，
由 Agent 主迴圈處理（`ToolResult.files`）。
"""

from pydantic import BaseModel, Field

from shield_ai.agent.events import FileProduced
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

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
            "檔名，只能用英文字母、數字、底線、連字號與點，例如 report.md、data.csv。"
            f"副檔名可用：{'、'.join(EXTENSIONS)}"
        ),
        pattern=_NAME_PATTERN,
    )
    content: str = Field(description="檔案的完整內容（UTF-8 文字）", max_length=MAX_CONTENT_CHARS)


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
        description=(
            "產生一個文字檔（程式碼、報告、表格等）附在回答上。"
            "內容很長、使用者要下載、或是程式碼檔案時使用。"
        ),
        args_model=CreateFileArgs,
        func=run,
        risk=Risk.WRITE,
        flag="tools.create_file",
        timeout_s=5,
        parallel_safe=True,
    )
