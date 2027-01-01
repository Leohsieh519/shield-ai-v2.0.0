"""平台中立的輸入訊息（docs/01-architecture.md §5.1）。

`adapters/discord` 把 `discord.Message` 或 interaction 轉成這裡的型別，Agent 只認得這些。
"""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class UserRef:
    id: int
    display_name: str
    role_ids: tuple[int, ...] = ()
    """在這個伺服器的身分組；私訊時是空的。"""


@dataclass(frozen=True, slots=True)
class Scope:
    channel_id: int
    guild_id: int | None = None
    """私訊時是 `None`。"""
    thread_id: int | None = None
    """使用者在既有討論串下指令時才有；bot 不開討論串（D4）。"""
    bot_dm: bool = False
    """使用者和 bot 的一對一私訊才是 True。

    群組私訊、使用者和朋友的私訊（user-install 的 Slash 指令）`guild_id` 也是 `None`，
    但頻道裡還有其他人，所以是 False。`dm_only` 記憶只在 True 時使用（10 §6.1）；
    預設 False，沒填的地方一律當成不是私訊。
    """
    assistant: str | None = None
    """和哪個自訂助理說話（`conversations.assistant` 的格式，#724）；None 是一般的 bot。

    放在這裡，讀寫「目前這段對話」的每個地方（歷史、附件、分支、自動記憶）就會依助理分開。
    """


@dataclass(frozen=True, slots=True)
class AttachmentRef:
    """只存參照，需要時才下載（大小上限見 docs/09-deployment.md §3.3）。"""

    id: int
    filename: str
    size: int
    url: str
    content_type: str | None = None


@dataclass(frozen=True, slots=True)
class MessageRef:
    channel_id: int
    message_id: int


@dataclass(frozen=True, slots=True)
class Persona:
    """這次說話的自訂助理（#724）。和回合一起存檔：暫停、提問之後接著做時還是同一個。"""

    name: str
    icon: str
    text: str
    """個性與專長：使用者寫的，不可以擴權。"""
    model: str | None = None
    """`Choice.key`；None 是用使用者平常的模型。"""

    @property
    def title(self) -> str:
        return f"{self.icon} {self.name}"


@dataclass(frozen=True, slots=True)
class InboundMessage:
    platform: Literal["discord"]
    user: UserRef
    scope: Scope
    text: str
    """要交給 Agent 的內容，原樣保留空白與換行（前綴與參數已切掉）。"""
    attachments: tuple[AttachmentRef, ...] = ()
    reply_to: MessageRef | None = None
    command: str = "問"
    """標準指令名稱，例如 `問`；對應 `ParsedCommand.command`。"""
    model: str | None = None
    """本次指定的模型（`-m` 或 `/問 模型:`）；優先順序最高（05 §3）。"""
    assistant: str | None = None
    """本次指定的自訂助理名稱（`-a` 或 `/問 助理:`，01 §5.11）。"""
    persona: Persona | None = None
    """這次說話的助理，由 `UserAssistants.pick` 依名稱、卡片或「在這裡都用它」填入。"""
    skill: str | None = None
    """`/技能 執行`、`&技能 執行` 指定的 Skill：這回合一開始就載入，不等模型判斷（#280）。

    其他入口一律是 `None`。
    """
    unattended: bool = False
    """排程自動執行，使用者不在場（#586）：只給唯讀工具與 `create_file`，不讀寫對話紀錄。"""
