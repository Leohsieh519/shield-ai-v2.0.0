"""審查擋下 / 警告時的事件紀錄介面（02 §4.4、#138）。

`agent` 與工具只認得這個 Protocol；實作在 `control/moderation.py`（寫進 `moderation_events`）。
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol

import structlog

from shield_ai.safety.moderation.moderator import Verdict

log = structlog.get_logger(__name__)

TAIPEI = timezone(timedelta(hours=8))

Target = Literal["input", "link", "image", "response", "image_prompt"]
"""`input`：使用者輸入、提問的自由輸入回答、附件的內容、`/設定` 的自訂指令；
`link`：連結的內容，不是貼的人寫的，所以不自動算違規（#691）；
`image`：使用者上傳的圖片，`content` 是圖片的 SHA-256；
`response`：bot 的回答、計畫項目、提問卡題目、產生的檔案；`image_prompt`：生圖 / 修圖提示詞。"""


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
    """`target=response` 時的提問：判斷是不是使用者誘導出來的回答。
    `target=image` 時是和圖片一起送出的文字，審核的人用來判斷情況。"""
    image: tuple[str, bytes] | None = field(default=None, repr=False)
    """被擋的圖片 `(MIME, 內容)`，只有 `target=image` 才有。"""


@dataclass(frozen=True, slots=True)
class Penalty:
    """寫入事件後觸發的自動冷卻（分級規則在 `control/moderation.py`）。"""

    until: datetime


def penalty_reply(penalty: Penalty) -> str:
    """被自動冷卻的那一則的回覆：不顯示原文與分類（#138）。"""
    until = penalty.until.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M")
    return f"⚠️ 這則內容不符合使用規範。多次違規，暫停使用到 {until}（台灣時間）。"


class ViolationLog(Protocol):
    async def record(self, event: ModerationEvent) -> Penalty | None: ...

    async def cleared(self, user_id: int, content: str) -> bool:
        """這個人的這段輸入最近有沒有被人工標成誤判，可以放行（#598）。"""
        ...


async def report(violations: ViolationLog | None, event: ModerationEvent) -> Penalty | None:
    """寫入事件並回傳觸發的自動冷卻。擋不擋只看審查結果：寫入或算次數失敗（例如 DB 被鎖住）
    只記 error log、不自動冷卻。"""
    if violations is None:
        return None
    try:
        return await violations.record(event)
    except Exception as exc:
        log.error("moderation_event_record_failed", error=type(exc).__name__)
        return None


async def cleared(violations: ViolationLog | None, user_id: int, content: str) -> bool:
    """使用者的輸入被審查擋下時，看是不是人工標成誤判的同一段內容（#598）。
    查不到就照審查結果擋下（fail-closed）。"""
    if violations is None:
        return False
    try:
        found = await violations.cleared(user_id, content)
    except Exception as exc:
        log.error("moderation_cleared_check_failed", error=type(exc).__name__)
        return False
    if found:
        log.info("moderation_cleared", user_id=user_id)
    return found
