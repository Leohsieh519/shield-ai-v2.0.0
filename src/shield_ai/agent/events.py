"""Agent 往外吐的事件（docs/01-architecture.md §5.1）。

Renderer 依這些事件更新卡片（docs/07-interaction-ui.md）。
`ApprovalRequested` 是 P3-4（#253、#269）。
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from shield_ai.providers.base import Effort, Usage

if TYPE_CHECKING:  # tools.base 會 import 這個模組（FileProduced）
    from shield_ai.tools.base import Risk


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ToolCallStarted:
    call_id: str
    name: str
    arguments: Mapping[str, Any]
    """已通過驗證的參數。可能含有來自不可信內容的值，顯示前要先處理。"""


@dataclass(frozen=True, slots=True)
class ToolCallFinished:
    call_id: str
    name: str
    ok: bool
    error: str | None = None
    """失敗時給使用者看的簡短原因（不含金鑰、內部路徑）。"""


@dataclass(frozen=True, slots=True)
class FileProduced:
    """工具產生的檔案或圖片，回答完成時附在回答卡上（07 §5.2）。

    檔案直接附在 Discord 訊息上，不在主機長期保存；圖片用供應商回傳的網址直接交給 Discord，
    不在本機落地（09 §2）。`data` 和 `url` 剛好有一個有值。
    """

    name: str
    """附件的檔名，同一個回答裡不重複（重複時後面的取代前面的）。"""
    data: bytes | None = None
    url: str | None = None
    source: str | None = None
    """Office 檔轉換前的文字：審查看這一份，`data` 直接讀是亂碼（#698）。"""


@dataclass(frozen=True, slots=True)
class PlanItem:
    text: str
    status: Literal["pending", "in_progress", "done"]


@dataclass(frozen=True, slots=True)
class PlanUpdated:
    items: tuple[PlanItem, ...]
    """完整的最新計畫，不是差異。"""


@dataclass(frozen=True, slots=True)
class Option:
    label: str
    description: str | None = None
    recommended: bool = False


QuestionKind = Literal[
    "single", "multi", "confirm", "text", "form", "file", "user", "channel", "role"
]


@dataclass(frozen=True, slots=True)
class FormField:
    """`form` 題型的一個欄位（07 §6.2）。"""

    id: str
    label: str
    kind: Literal["text", "select", "checkbox"]
    options: tuple[str, ...] = ()
    """只有 `select` 使用。"""
    required: bool = True
    placeholder: str | None = None


@dataclass(frozen=True, slots=True)
class Question:
    """`ask_user` 的一題（docs/07-interaction-ui.md §6.1）。"""

    id: str
    prompt: str
    kind: QuestionKind
    options: tuple[Option, ...] = ()
    """只有 `single`、`multi` 使用。"""
    allow_other: bool = True
    """`single`、`multi` 是否附加「其他（自己輸入）」。"""
    min_values: int = 1
    max_values: int = 1
    """`multi`、`file`、`user`、`channel`、`role` 最少 / 最多選（上傳）幾個。"""
    fields: tuple[FormField, ...] = ()
    """只有 `form` 使用。"""


@dataclass(frozen=True, slots=True)
class QuestionAsked:
    """Agent 暫停等待回答；UI 收到答案後呼叫 `Agent.resume`。"""

    questions: tuple[Question, ...]
    reason: str | None = None
    timeout_minutes: int = 30


@dataclass(frozen=True, slots=True)
class ApprovalRequested:
    """Agent 停下來等使用者核准一個工具呼叫（07 §7）；UI 收到決定後呼叫 `Agent.approve`。"""

    call_id: str
    tool: str
    preview: str
    """參數預覽（截斷、已遮罩金鑰類欄位）。參數可能含有來自不可信內容的值，顯示前要先處理。"""
    risk: "Risk"
    reason: str
    """模型在這一步寫的文字（截斷）；沒寫時是空字串。"""
    confirm: str | None = None
    """要本人確認的說明（`ToolSpec.confirm`，#586）；有值時卡片顯示它，不顯示參數。"""


TaskState = Literal[
    "running",
    "waiting_answer",
    "waiting_approval",
    "paused",
    "completed",
    "failed",
    "limit",
    "cancelled",
]
"""任務狀態（07 §4.2，#253）。"""


@dataclass(frozen=True, slots=True)
class StateChanged:
    """任務狀態改變（#259）。目前只送兩種：`paused`（使用者暫停，回合到此結束）、
    `limit`（步數用完，接著強制回答）。完成、失敗、提問仍用 `TurnCompleted` /
    `TurnFailed` / `QuestionAsked` 表示。"""

    state: TaskState
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ModelOption:
    key: str
    name: str
    detail: str
    """這次扣幾點。"""


@dataclass(frozen=True, slots=True)
class Queued:
    """供應商同時請求的名額滿了，正在排隊（#617）；等超過幾秒才會送。"""

    position: int
    """排第幾位；0 是輪到了，不用再顯示。"""
    note: str = ""
    """換模型要扣多少點數的說明；沒有可以換的模型時是空的。"""
    options: tuple[ModelOption, ...] = ()
    """不想等時可以改用的別家模型（`Agent.switch_model`）；已經開始回答的回合不能換。"""


@dataclass(frozen=True, slots=True)
class TurnCompleted:
    text: str
    """完整的最終回答（已通過輸出審查）。"""
    model: str
    """實際回答的模型顯示名稱。"""
    fallback_from: str | None = None
    """改用備援模型時，原本選擇的模型（卡片 footer 要註明，05 §5）。"""
    effort: Effort | None = None
    """最後一步實際送給模型的思考強度；None 是沒送（模型不能設定）。footer 用（#115）。"""
    usage: Usage | None = None
    new_conversation: bool = False
    """這次回答開始了新的對話（沒有可接續的歷史）；卡片頁尾顯示「-# 🆕 新對話」（11 §2.1）。"""
    notice: str | None = None
    """要告訴使用者的計費說明，例如點數不夠、改用較便宜的模型（05 §4、#318）；顯示在頁尾。"""
    sources: tuple[str, ...] = ()
    """這回合讀過的網址，依讀到的順序；使用者選「不用附上來源」時是空的（#597）。"""
    sources_id: str | None = None
    """`sources` 有存下來時是它的編號（session_id），卡片才放「🔗 全部來源」（#660）。"""
    memories: tuple[int, ...] = ()
    """這回合帶入的長期記憶的編號（只有編號，不含內容）；卡片才放「🧠 參考的記憶」（#734）。"""


@dataclass(frozen=True, slots=True)
class TurnFailed:
    message: str
    """給使用者看的原因（例如「審查暫時無法使用」），不含內部細節。"""
    retryable: bool = False


AgentEvent = (
    TextDelta
    | ToolCallStarted
    | ToolCallFinished
    | FileProduced
    | PlanUpdated
    | QuestionAsked
    | ApprovalRequested
    | StateChanged
    | Queued
    | TurnCompleted
    | TurnFailed
)
