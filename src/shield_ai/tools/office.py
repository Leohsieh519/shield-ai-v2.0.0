"""產生 Office 檔共用的部分：讀 Markdown 的行內語法與表格、打包成檔案（#698、#711）。

docx、xlsx、pptx 都是 zip 裡的 XML，只用標準函式庫寫（原因見 docs/12-attachments-and-media.md §4）。
"""

import io
import re
import zipfile
from collections.abc import Mapping
from urllib.parse import quote, urlsplit

OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006"

INVALID = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
"""XML 1.0 不允許的字元，留著 Office 會打不開。"""
_URL = r"https?://(?:[^\s()<>]|\([^\s()<>]*\)){1,2000}"
# 長度都有上限：沒有配對的符號很多時，才不會每個都往後找到底
INLINE = re.compile(
    r"\\(?P<escaped>[\\`*_{}\[\]()#+\-.!|~<>])"
    r"|`(?P<code>[^`]{1,1000})`"
    r"|\*\*\*(?P<both>(?!\s).{1,1000}?)\*\*\*"
    r"|\*\*(?P<bold>(?!\s).{1,1000}?)\*\*"
    r"|(?<!\w)__(?P<bold2>(?!\s).{1,1000}?)__(?!\w)"
    r"|\*(?P<italic>(?![\s*]).{1,1000}?)(?<!\s)\*"
    r"|(?<!\w)_(?P<italic2>(?![\s_]).{1,1000}?)(?<!\s)_(?!\w)"
    r"|~~(?P<strike>(?!\s).{1,1000}?)~~"
    rf"|\[(?P<label>[^\[\]]{{1,500}})\]\(<?(?P<target>{_URL})>?\)"
    r"|(?P<url>https?://[^\s()<>\"'（）「」『』【】，。、；：！？|]{1,2000})"
    r"|(?P<br><br\s*/?>)",
    re.IGNORECASE,
)
DIVIDER = re.compile(r"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
"""表格欄名下面的分隔線。"""
_CELL = re.compile(r"(?<!\\)\|")


class Unfit(Exception):
    """這個版面或圖表放不進這些內容；訊息說明原因，給模型看。"""


def link_target(url: str) -> str | None:
    """寫得進檔案的網址；格式錯誤的網址會讓 Office 說整個檔案損毀，所以只留文字。"""
    try:
        parts = urlsplit(url)
        if not parts.hostname or parts.port == 0:
            return None
    except ValueError:
        return None
    return re.sub(r'[<>"{}|\\^`]', lambda found: quote(found[0]), url)


def table_cells(line: str) -> list[str]:
    """表格的一列，還沒處理行內語法。"""
    row = line.strip().removeprefix("|")
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip() for cell in _CELL.split(row)]


def plain(text: str) -> str:
    """去掉行內語法，只留文字；連結的網址寫在後面。"""

    def shown(found: re.Match[str]) -> str:
        kind = found.lastgroup or ""
        if kind == "br":
            return "\n"
        if kind == "target":
            return f"{found['label']}（{found['target']}）"
        return found[kind] if kind in ("escaped", "code", "url") else plain(found[kind])

    return INLINE.sub(shown, text)


def package(parts: Mapping[str, str | bytes]) -> bytes:
    """檔案裡的路徑 → XML（或內嵌的檔案），打包成 Office 檔。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as file:
        for name, part in parts.items():
            if isinstance(part, str):
                part = f'<?xml version="1.0" encoding="UTF-8"?>\n{part}'
            file.writestr(name, part)
    return buffer.getvalue()
