"""互動元件 `custom_id` 的編碼與解碼（docs/07-interaction-ui.md §8）。

格式：`sa:{版本}:{動作}:{session_id}:{參數}`，上限 100 字元。
Handler 只靠解出來的 session 去 DB 讀狀態，所以 bot 重啟後舊按鈕還能按。
"""

import re
from dataclasses import dataclass

VERSION = 1
MAX_LENGTH = 100
"""Discord 對 `custom_id` 的長度上限。"""

PATTERN = r"sa:(?P<version>[0-9]+):(?P<action>[^:]+):(?P<session_id>[^:]+):(?P<param>[^:]*)"
"""給 `DynamicItem` 的 `template` 用；比對所有版本，過期與否由 `CustomId.expired` 判斷。"""

_RE = re.compile(PATTERN)


@dataclass(frozen=True, slots=True)
class CustomId:
    action: str
    session_id: str
    param: str = ""
    version: int = VERSION

    @property
    def expired(self) -> bool:
        """舊版格式的按鈕：handler 應回覆 `theme.EXPIRED_BUTTON`，不要執行動作。"""
        return self.version != VERSION


def encode(action: str, session_id: str, param: str = "") -> str:
    """產生 `custom_id`。欄位不合法或超過長度是程式錯誤，直接拋出 `ValueError`。"""
    for name, value in (("action", action), ("session_id", session_id), ("param", param)):
        if ":" in value:
            raise ValueError(f"{name} 不能含有 ':'")
    if not action or not session_id:
        raise ValueError("action 與 session_id 不能是空字串")
    custom_id = f"sa:{VERSION}:{action}:{session_id}:{param}"
    if len(custom_id) > MAX_LENGTH:
        raise ValueError(f"custom_id 超過 {MAX_LENGTH} 字元：{len(custom_id)}")
    return custom_id


def decode(custom_id: str) -> CustomId | None:
    """解析 `custom_id`；不是本專案的格式時回傳 `None`。"""
    match = _RE.fullmatch(custom_id)
    if match is None:
        return None
    return CustomId(
        action=match["action"],
        session_id=match["session_id"],
        param=match["param"],
        version=int(match["version"]),
    )
