"""檢查過參數、準備執行的工具呼叫（執行的部分還在 `loop.py`，#664）。"""

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from shield_ai.providers.base import ToolCall
from shield_ai.tools.base import ToolSpec


@dataclass(slots=True)
class Prepared:
    call: ToolCall
    spec: ToolSpec | None
    args: BaseModel | None
    shown_args: dict[str, Any]
    error: str | None
    """還沒執行就失敗的原因（給模型看）。"""
    confirm: str | None = None
    """確認卡上的說明（`ToolSpec.confirm`，#586）。"""
