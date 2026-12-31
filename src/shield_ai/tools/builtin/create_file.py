"""`create_file`：產生文字類檔案與 Office 檔，附在回答上（docs/06 §2.1）。

檔案直接附在 Discord 訊息上，不在主機長期保存（09 §2）。內容和回答一樣要經過輸出審查，
由 Agent 主迴圈處理（`ToolResult.files`）。

寫好的檔案可以只改其中一段（`replace`），不用整份重寫：重寫很慢，也可能漏掉內容（#617）。
長的檔案可以分段寫（`append`）：每一段都交出目前為止的整份檔案，同名的後面取代前面，
所以寫到一半步數用完或輸出被切掉時，使用者還是拿得到前面的部分（#597）。

Office 檔（#698、#711）：模型一樣寫 Markdown，暫存的也是 Markdown，交出檔案時才由
`tools/word.py`、`excel.py`、`slides.py` 轉換。審查看的是 Markdown（`FileProduced.source`），
因為 Office 檔是壓縮檔，直接讀是亂碼。
"""

import asyncio
from collections import OrderedDict
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from shield_ai.agent.events import FileProduced
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.excel import to_xlsx
from shield_ai.tools.palette import PALETTES
from shield_ai.tools.slides import to_pptx
from shield_ai.tools.word import to_docx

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
    "jsx",
    "ts",
    "tsx",
    "py",
    "sql",
    "java",
    "kt",
    "c",
    "h",
    "cpp",
    "hpp",
    "cs",
    "go",
    "rs",
    "php",
    "rb",
    "swift",
    "toml",
    "ini",
    "docx",
    "xlsx",
    "pptx",
)
"""文字、程式的原始碼與 Office 檔。雙擊就會執行的 script（sh、bat、ps1…）不允許。"""
MAX_CONTENT_CHARS = 100_000
"""內容上限：模型一次輸出本來就寫不了更長，也避免審查送出過大的內容。"""

MAX_DRAFTS = 50
"""為了接著寫而留在記憶體的檔案數；超過時丟掉最久沒用的。不寫進硬碟。"""

_NAME_PATTERN = rf"^[A-Za-z0-9][A-Za-z0-9_\-.]{{0,59}}\.({'|'.join(EXTENSIONS)})$"


class CreateFileArgs(BaseModel):
    filename: str = Field(
        description=(
            "File name: letters, digits, underscore, hyphen and dot only, e.g. report.md, "
            f"data.csv. Allowed extensions: {', '.join(EXTENSIONS)}. Use .docx only when the user "
            "asks for a Word file; otherwise use .md for documents. Use .xlsx only when the user "
            "asks for an Excel file, .pptx only when the user asks for slides or PowerPoint."
        ),
        pattern=_NAME_PATTERN,
    )
    content: str = Field(
        description=(
            "File content (UTF-8 text); with append, only the new part. For .docx write Markdown "
            "(headings, lists, tables, bold, links); it is converted to a Word document. For .xlsx "
            "write one Markdown heading plus one table per sheet: the column names are row 1, data "
            "starts at row 2 (=D2*E2), and a last row named 合計 is styled as the total. Formulas "
            "may only use + - * / ( ), cells of the same sheet, and SUM, AVERAGE, COUNT, MIN, MAX, "
            "ROUND; write plain values for anything else. For .pptx: # is the cover (and later "
            "section pages), each ## is one slide with a few short bullets or one table; end the "
            "cover heading with a colour set. End a ## heading with a layout to choose one: "
            "{steps} for '1. name：detail' lists, "
            "{cards} for '- name：detail', {stats} for '- 95%：meaning', {compare} for two ### "
            "groups, {bullets} for a plain list. Use several different layouts. Colour sets go at "
            f"the end of the first heading of a .pptx or .xlsx: one of {', '.join(PALETTES)} "
            "(# Title {ocean}), or the main and accent colours the user asked for "
            "(# Title {#0B2545 #1D9A9A}). A chart is drawn "
            "from the table under a heading (## in .pptx, any sheet in .xlsx) that ends with "
            "{bar}, {line} or {pie}; name the columns when there are several: "
            "{bar：季度、去年、今年}."
        ),
        max_length=MAX_CONTENT_CHARS,
    )
    append: bool = Field(
        default=False,
        description=(
            "true = add to the end of a file created earlier in this answer. Write long files in "
            "several calls, one section each (about 1500 words at most)."
        ),
    )
    replace: str = Field(
        default="",
        description=(
            "To correct a file created earlier in this answer: the exact text to replace with "
            "content. It must appear exactly once, so copy a whole sentence."
        ),
    )


def make_create_file() -> ToolSpec:
    drafts: OrderedDict[tuple[str, str], str] = OrderedDict()

    async def run(args: CreateFileArgs, ctx: ToolContext) -> ToolResult:
        content = args.content.removeprefix("\ufeff")
        key = (ctx.session_id, args.filename)
        if args.append or args.replace:
            if key not in drafts:
                return ToolResult(
                    f"沒有 {args.filename} 可以接著寫或修改，請先建立它。", is_error=True
                )
            before = drafts[key]
            if args.replace:
                if (found := before.count(args.replace)) != 1:
                    return ToolResult(
                        f"要替換的文字在檔案裡出現 {found} 次，要剛好 1 次；檔案沒有改變。",
                        is_error=True,
                    )
                content = before.replace(args.replace, content)
            else:
                content = f"{before}{'' if before.endswith(chr(10)) else chr(10)}{content}"
            if len(content) > MAX_CONTENT_CHARS:
                return ToolResult("檔案太長，這一段沒有加上；前面的內容還在。", is_error=True)
        drafts[key] = content
        drafts.move_to_end(key)
        if len(drafts) > MAX_DRAFTS:
            drafts.popitem(last=False)
        note = ""
        if args.filename.endswith(".docx"):
            data = await asyncio.to_thread(to_docx, content)
            file = FileProduced(args.filename, data=data, source=content)
        elif args.filename.endswith(".xlsx"):
            try:
                data, results, advice = await asyncio.to_thread(to_xlsx, content)
            except ValueError as exc:
                # 內容留著：列數多時整份重寫很慢，也可能漏掉
                return ToolResult(
                    f"還沒有產生 {args.filename}：{exc}。內容已經留著，用 replace 只改那一格就好。",
                    is_error=True,
                )
            file = FileProduced(args.filename, data=data, source=content)
            if results:
                note = "\n公式算好的結果（回答裡提到時要用同樣的數字）：" + "；".join(results)
            if advice:
                note += "\n" + "；".join(advice)
        elif args.filename.endswith(".pptx"):
            try:
                data, advice = await asyncio.to_thread(to_pptx, content)
            except ValueError as exc:
                return ToolResult(
                    f"還沒有產生 {args.filename}：{exc}。內容已經留著，用 replace 只改那一段就好。",
                    is_error=True,
                )
            file = FileProduced(args.filename, data=data, source=content)
            if advice:
                note = "\n可以用 replace 改得更好的地方：" + "；".join(advice)
        else:
            # 沒有 BOM 時，中文版 Excel 會用 Big5 開 CSV，中文變亂碼
            excel = args.filename.endswith((".csv", ".tsv"))
            data = content.encode("utf-8-sig" if excel else "utf-8")
            file = FileProduced(args.filename, data=data)
        return ToolResult(
            f"{args.filename} 目前有 {len(data):,} 位元組，會附在回答上。"
            "還有內容就用 append 接著寫，要改其中一段用 replace。"
            f"回答裡不用再貼一次全文。{note}",
            files=(file,),
        )

    return ToolSpec(
        name="create_file",
        group="files",
        keywords=(
            "檔案",
            "下載",
            "匯出",
            "CSV",
            "Excel",
            "Word",
            "docx",
            "xlsx",
            "試算表",
            "PowerPoint",
            "pptx",
            "簡報",
            "投影片",
            "表格",
            "文件",
            "程式碼",
            "file",
            "export",
            "download",
        ),
        loading="deferred",
        description="Attach a file (code, report, table, Word, Excel, slides...) to the answer.",
        when_to_use="the user wants a file to download, or the content is long code or data.",
        args_model=CreateFileArgs,
        func=run,
        risk=Risk.WRITE,
        flag="tools.create_file",
        timeout_s=5,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_create_file()
