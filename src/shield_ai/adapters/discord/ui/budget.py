"""Components V2 的元件數 / 字數預算，以及長答案的切分（docs/07-interaction-ui.md §1、§5.3）。"""

import re
from dataclasses import dataclass

from discord import ui

MAX_COMPONENTS = 40
"""每則訊息最多 40 個元件（含巢狀與 Section 的 accessory）。"""
MAX_TEXT = 4000
"""每則訊息所有 `TextDisplay` 合計的字數上限。"""
CHUNK_LIMIT = 3500
"""單則訊息放答案的字數；留空間給頁尾、來源等其他文字（07 §5.3）。"""
FILE_THRESHOLD = 12000
"""超過這個字數改成摘要 + .md 檔（07 §5.3）。"""


def within_limits(view: ui.LayoutView) -> bool:
    """送出前檢查：元件數 ≤ 40、`TextDisplay` 合計 ≤ 4000 字。"""
    return view.total_children_count <= MAX_COMPONENTS and view.content_length() <= MAX_TEXT


# CommonMark 的程式碼圍欄：最多 3 個空白縮排，3 個以上的 ` 或 ~。
# ` 圍欄的後面不能再有 `：「```pip install x```」是寫在同一行的程式碼，不是圍欄的開頭。
_FENCE = re.compile(r" {0,3}(`{3,}(?!.*`)|~{3,})(.*)")


@dataclass(frozen=True, slots=True)
class _Fence:
    opener: str
    """開頭那一行（不含換行），切段後在下一段原樣重開，語言標記才不會不見。"""
    marker: str
    """關閉圍欄用的符號，例如 ``` 或 ~~~~。"""


def _next_fence(fence: _Fence | None, line: str) -> _Fence | None:
    match = _FENCE.fullmatch(line.rstrip("\r\n"))
    if match is None:
        return fence
    marker, rest = match[1], match[2]
    if fence is None:
        return _Fence(opener=line.rstrip("\r\n"), marker=marker)
    if marker[0] == fence.marker[0] and len(marker) >= len(fence.marker) and not rest.strip():
        return None
    return fence


def _wrap(lines: list[str], width: int) -> list[str]:
    """把超過 `width` 的單一行硬切成多行，保證每段都能前進。"""
    out: list[str] = []
    for line in lines:
        while len(line) > width:
            out.append(line[:width])
            line = line[width:]
        out.append(line)
    return out


def _render(lines: list[str], start: _Fence | None, end: _Fence | None) -> str:
    text = "".join(lines)
    if start is not None:
        text = start.opener + "\n" + text
    if end is not None:
        text += ("" if text.endswith("\n") else "\n") + end.marker
    return text


def split_text(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """把長答案切成每段 ≤ `limit` 字的多段。

    盡量在段落（空白行）之間切；程式碼區塊被切開時，這段結尾補上關閉圍欄、
    下一段開頭用原本的開頭行重新打開。除了補上的圍欄，內容一個字都不改。
    """
    if len(text) <= limit:
        return [text]
    lines = _wrap(text.splitlines(keepends=True), limit // 2)
    # fences[i] = 第 i 行「之前」的圍欄狀態。
    fences: list[_Fence | None] = [None]
    for line in lines:
        fences.append(_next_fence(fences[-1], line))

    chunks: list[str] = []
    start = 0
    while start < len(lines):
        opener = fences[start]
        size = len(opener.opener) + 1 if opener is not None else 0
        end = start
        cut: int | None = None
        blank = True
        """到目前為止只有空白行：在這裡切會送出一則空的訊息（#437）。"""
        while end < len(lines):
            line, after = lines[end], fences[end + 1]
            tail = len(after.marker) + (0 if line.endswith("\n") else 1) if after else 0
            if end > start and size + len(line) + tail > limit:
                break
            size += len(line)
            end += 1
            if line.strip():
                blank = False
            elif after is None and not blank:
                cut = end
        if end == len(lines) or cut is None:
            cut = end
        chunks.append(_render(lines[start:cut], fences[start], fences[cut]))
        start = cut
    return chunks
