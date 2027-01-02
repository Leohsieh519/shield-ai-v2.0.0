"""狀態圖示、顏色與文字常數，集中管理方便改風格（docs/07-interaction-ui.md §3、§4.2）。

顏色只是輔助：每個狀態一定同時有圖示和文字，色盲使用者或通知預覽中也看得懂。
"""

from dataclasses import dataclass
from enum import StrEnum


class TaskState(StrEnum):
    """任務卡的狀態（07 §4.2 狀態機）。"""

    PLANNING = "planning"
    RUNNING = "running"
    WAITING_ANSWER = "waiting_answer"
    WAITING_APPROVAL = "waiting_approval"
    PAUSED = "paused"
    DONE = "done"
    FAILED = "failed"
    LIMIT_REACHED = "limit_reached"


@dataclass(frozen=True, slots=True)
class StateStyle:
    icon: str
    color: int
    """`Container(accent_color=...)` 用的 RGB 值。"""
    label: str


SLATE_BLUE = 0x64748B
BLUE = 0x3B82F6
PURPLE = 0x8B5CF6
ORANGE = 0xF97316
GRAY = 0x9CA3AF
GREEN = 0x22C55E
RED = 0xEF4444
YELLOW = 0xEAB308

STATE_STYLES: dict[TaskState, StateStyle] = {
    TaskState.PLANNING: StateStyle("🧭", SLATE_BLUE, "規劃中"),
    TaskState.RUNNING: StateStyle("⏳", BLUE, "執行中"),
    TaskState.WAITING_ANSWER: StateStyle("❓", PURPLE, "等待回答"),
    TaskState.WAITING_APPROVAL: StateStyle("🛡️", ORANGE, "等待核准"),
    TaskState.PAUSED: StateStyle("⏸", GRAY, "已暫停"),
    TaskState.DONE: StateStyle("✅", GREEN, "完成"),
    TaskState.FAILED: StateStyle("❌", RED, "失敗"),
    TaskState.LIMIT_REACHED: StateStyle("⚠️", YELLOW, "已達步數上限"),
}

ANSWER_COLOR: int | None = None
"""回答卡沒有狀態色（07 §3）。"""
QUESTION_COLOR = PURPLE
"""嵌在卡片中的 `ask_user` 提問區塊（07 §6.3）。"""
APPROVAL_COLOR = ORANGE
"""嵌在卡片中的核准區塊（07 §7）。"""

CURSOR = "▌"
"""串流中答案結尾的游標（07 §5.1）。"""
THINKING = "💭 思考中…"
"""收到思考內容時顯示的狀態行；思考內容本身不顯示（07 §5.1）。"""
STOP_LABEL = "停止"
STOP_EMOJI = "⏹"
"""回答卡進行中的停止按鈕（07 原則 3）。"""
FOLLOW_LABEL = "接著問"
FOLLOW_EMOJI = "💬"
"""回答卡完成後的「💬 接著問」按鈕，任何人都可以按（11 §2.2）。"""
SOURCES_LABEL = "全部來源"
SOURCES_EMOJI = "🔗"
"""來源在卡片上列不完時的按鈕，任何人都可以按（#660）。"""
MEMORIES_LABEL = "參考的記憶"
MEMORIES_EMOJI = "🧠"
"""回答前帶入了長期記憶時的按鈕，只有提問者本人能按（10 §6.2、#734）。"""
UNDO_LABEL = "復原"
UNDO_EMOJI = "↩️"
"""回答卡「🧠 已記住」旁的復原按鈕，只有提問者本人能按（10 §4.1）。"""
FORGET_LABEL = "不要記"
"""自動記住的事在下一次回答時顯示「🧠 我記住了 ・ [不要記]」，效果和復原一樣（10 §4.2）。"""
OPEN_PRIVATE_LABEL = "開啟（只有你看得到）"
OPEN_PRIVATE_EMOJI = "🔒"
"""前綴指令不能回 ephemeral：私密面板先回這顆按鈕（07 §10）。"""
EXPIRED_BUTTON = "這個按鈕已過期，請重新下指令。"
"""舊版 `custom_id` 被按下時的 ephemeral 回覆（07 §8）。"""
