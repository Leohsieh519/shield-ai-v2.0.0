"""存取控制的介面（02 §1、§3.1、§3.5，#118）。實作在之後的 Issue。"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class Role(StrEnum):
    """角色（02 §1）。Owner 由 `OWNER_IDS` 決定；Developer 存在 `users` 資料表。"""

    OWNER = "owner"
    DEVELOPER = "developer"
    GUILD_ADMIN = "guild_admin"
    """Discord 伺服器的「管理伺服器」權限，只在該伺服器有效。"""
    USER = "user"


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    reason: str | None = None
    """不允許時給使用者看的原因（例如「維護中」）；允許時是 None。"""


class AccessGate(Protocol):
    async def check(self, user_id: int, guild_id: int | None, channel_id: int) -> Decision:
        """這位使用者現在能不能在這個地方使用 bot。`guild_id` 在私訊是 None。

        依序判斷，第一個不允許的就回傳：

        1. **黑名單**（使用者 / 伺服器 / 頻道）：永遠優先，關閉內測模式後仍然有效；
           `until` 還沒到是冷卻，NULL 是永久封鎖（02 §3.5）。
        2. **內測模式**：開啟時只有內測名單（`beta_access`）中的使用者，或在名單中的伺服器裡，
           才能使用（F10）。
        3. **緊急停止 / 維護模式**（`runtime_settings`）：緊急停止時所有人都不能用，只回「維護中」；
           維護模式時只有 Owner / Developer 能用（02 §3.1）。

        伺服器名單、使用者名單、黑名單的組合規則要有單元測試（02 §3.5）。
        """
        ...
