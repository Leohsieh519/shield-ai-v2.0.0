"""工具的共用型別（docs/01-architecture.md §5.2、§6.2、§6.3）。

`ToolRegistry` 見 #233 的第 2 個 PR。
"""

import html
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel

from shield_ai.agent.events import FileProduced
from shield_ai.agent.inbound import Scope, UserRef


class Risk(StrEnum):
    NONE = "none"
    READ_EXTERNAL = "read_external"
    WRITE = "write"
    DANGEROUS = "dangerous"
    """執行前要在 Discord 取得核准（Phase 3）。"""


@dataclass(frozen=True, slots=True)
class ToolContext:
    session_id: str
    user: UserRef
    scope: Scope


UNTRUSTED_END = "</untrusted_content>"
_TAG_RE = re.compile(r"<(\s*/?\s*untrusted_content)", re.IGNORECASE)


def wrap_untrusted(content: str, *, source: str) -> str:
    """把外部內容包進 `<untrusted_content>`（01 §6.3）；內容裡的標記會被跳脫，無法提早結束區塊。"""
    body = _TAG_RE.sub(r"&lt;\1", content)
    attr = html.escape(source, quote=True)
    return f'<untrusted_content source="{attr}">\n{body}\n{UNTRUSTED_END}'


@dataclass(frozen=True, slots=True)
class ToolResult:
    content: str
    """交給模型的文字。"""
    sources: tuple[str, ...] = ()
    """讀過的網址；回合完成時列在卡片上。"""
    seen: tuple[str, ...] = ()
    """只看過標題與摘要的網址；沒有讀過任何一頁時才列出。"""
    is_error: bool = False
    files: tuple[FileProduced, ...] = ()
    """要附在回答上的檔案或圖片；Agent 主迴圈審查後轉成 `FileProduced` 事件。"""

    @classmethod
    def untrusted(
        cls,
        content: str,
        *,
        source: str,
        sources: tuple[str, ...] = (),
        seen: tuple[str, ...] = (),
    ) -> "ToolResult":
        """外部內容（網頁、搜尋結果、MCP、使用者檔案）一律用這個包起來（§6.3）。

        內容裡的 `<untrusted_content` / `</untrusted_content` 會被跳脫，
        假的結束標記無法提早結束區塊。
        """
        return cls(wrap_untrusted(content, source=source), sources=sources, seen=seen)


ToolFunc = Callable[[Any, ToolContext], Awaitable[ToolResult]]
"""`async def f(args: <ArgsModel>, ctx: ToolContext) -> ToolResult`。"""


@dataclass(frozen=True, slots=True)
class ToolExample:
    """送給模型的使用範例：什麼情況、帶什麼參數（#233）。"""

    situation: str
    args: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    """一句話說這個工具做什麼（英文）。送給模型的完整說明見 `prompt`。"""
    args_model: type[BaseModel]
    """參數的 Pydantic model；JSON Schema 由它產生，不手寫。"""
    func: ToolFunc
    risk: Risk
    flag: str | None = None
    """對應的功能旗標，例如 `tools.web_search`。"""
    timeout_s: float = 20
    parallel_safe: bool = False
    confirm: ToolFunc | None = None
    """執行前一定要**提問者本人**確認（#586）：回傳確認卡上寫給人看的說明，不能做時回錯誤。

    和風險等級的核准不同：伺服器的核准者設定與「本任務都允許」都不適用。
    """
    when_to_use: str = ""
    """遇到什麼情況用（英文，「Use when…」的內容；不寫「MUST」）。"""
    when_not_to_use: str = ""
    """什麼情況不用、改用哪個工具。"""
    examples: tuple[ToolExample, ...] = ()
    """1–5 個範例。各家 API 不一定有範例欄位，所以接在說明後面送出。"""
    group: str = ""
    """分組（web、taiwan_weather、memory…）；`tool_search` 比對與列出延遲載入的工具用。"""
    keywords: tuple[str, ...] = ()
    """`tool_search` 比對用的別名，中英都可以（「天氣」「下雨」「weather」）。"""
    loading: Literal["always", "deferred"] = "always"
    """一開始就提供，或要 `tool_search` 找到才提供（#233）。"""

    @property
    def prompt(self) -> str:
        """送給模型的說明：`description` + 使用時機 + 範例，由欄位組合，不手寫一大段（#233）。"""
        parts = [self.description]
        if self.when_to_use:
            parts.append(f"Use when: {self.when_to_use}")
        if self.when_not_to_use:
            parts.append(f"Do not use when: {self.when_not_to_use}")
        if self.examples:
            parts.append(
                "Examples:\n"
                + "\n".join(
                    f"- {e.situation} → {json.dumps(e.args, ensure_ascii=False)}"
                    for e in self.examples
                )
            )
        return "\n\n".join(parts)
