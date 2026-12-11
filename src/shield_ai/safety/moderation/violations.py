"""審查擋下 / 警告時的事件紀錄介面（02 §4.4、#138）。

`agent` 與工具只認得這個 Protocol；實作在 `control/moderation.py`（寫進 `moderation_events`）。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

import structlog

from shield_ai.safety.moderation.moderator import Verdict

log = structlog.get_logger(__name__)

Target = Literal["input", "response", "image_prompt"]
"""`input`：使用者輸入、提問的自由輸入回答；`response`：bot 的回答、計畫項目、提問卡題目、
產生的檔案；`image_prompt`：生圖 / 修圖提示詞。"""


@dataclass(frozen=True, slots=True)
class ModerationEvent:
    user_id: int
    """送出內容的使用者（回答被擋時是提問的人）。"""
    guild_id: int | None
    channel_id: int
    """討論串裡是 thread id（同 `place_id`）。"""
    session_id: str | None
    target: Target
    verdict: Verdict
    content: str
    """被審查的內容；只有 `block` 會加密存片段，其餘只存雜湊。"""
    prompt: str | None = None
    """`target=response` 時的提問：判斷是不是使用者誘導出來的回答。"""


@dataclass(frozen=True, slots=True)
class Penalty:
    """寫入事件後觸發的自動冷卻（分級規則是 #138 的下一個 PR）。"""

    until: datetime


class ViolationLog(Protocol):
    async def record(self, event: ModerationEvent) -> Penalty | None: ...


async def report(violations: ViolationLog | None, event: ModerationEvent) -> Penalty | None:
    """寫入事件；失敗只記 warning。擋不擋只看審查結果，記錄失敗不影響回答。"""
    if violations is None:
        return None
    try:
        return await violations.record(event)
    except Exception as exc:
        log.warning("moderation_event_record_failed", error=type(exc).__name__)
        return None
