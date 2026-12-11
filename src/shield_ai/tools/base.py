"""工具的共用型別（docs/01-architecture.md §5.2、§6.2、§6.3）。

`@tool` 裝飾器與 `ToolRegistry` 在 tools 的 Issue 實作。
"""

import html
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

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


_TAG_RE = re.compile(r"<(\s*/?\s*untrusted_content)", re.IGNORECASE)


def wrap_untrusted(content: str, *, source: str) -> str:
    """把外部內容包進 `<untrusted_content>`（01 §6.3）；內容裡的標記會被跳脫，無法提早結束區塊。"""
    body = _TAG_RE.sub(r"&lt;\1", content)
    attr = html.escape(source, quote=True)
    return f'<untrusted_content source="{attr}">\n{body}\n</untrusted_content>'


@dataclass(frozen=True, slots=True)
class ToolResult:
    content: str
    """交給模型的文字。"""
    sources: tuple[str, ...] = ()
    is_error: bool = False
    files: tuple[FileProduced, ...] = ()
    """要附在回答上的檔案或圖片；Agent 主迴圈審查後轉成 `FileProduced` 事件。"""

    @classmethod
    def untrusted(cls, content: str, *, source: str, sources: tuple[str, ...] = ()) -> "ToolResult":
        """外部內容（網頁、搜尋結果、MCP、使用者檔案）一律用這個包起來（§6.3）。

        內容裡的 `<untrusted_content` / `</untrusted_content` 會被跳脫，
        假的結束標記無法提早結束區塊。
        """
        return cls(wrap_untrusted(content, source=source), sources=sources)


ToolFunc = Callable[[Any, ToolContext], Awaitable[ToolResult]]
"""`async def f(args: <ArgsModel>, ctx: ToolContext) -> ToolResult`。"""


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    """參數的 Pydantic model；JSON Schema 由它產生，不手寫。"""
    func: ToolFunc
    risk: Risk
    cost_weight: int = 1
    """每日工具使用次數（02 §3.4）的權重：每執行一次算幾次；0 是不計。"""
    flag: str | None = None
    """對應的功能旗標，例如 `tools.web_search`。"""
    timeout_s: float = 20
    parallel_safe: bool = False
