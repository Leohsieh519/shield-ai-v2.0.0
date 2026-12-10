"""`/無痕`：開啟期間不讀也不寫長期記憶與對話歷史，結束後什麼都不留（10 §6.2、11 §3.9）。

狀態只在記憶體：bot 重啟後全部關閉。開啟期間每張卡片的頁尾都有「🕶 無痕模式」，
少了它使用者就看得出已經關閉。
"""


class Incognito:
    def __init__(self) -> None:
        self._users: set[int] = set()

    def toggle(self, user_id: int) -> bool:
        """切換並回傳切換後是否為無痕。"""
        if user_id in self._users:
            self._users.discard(user_id)
            return False
        self._users.add(user_id)
        return True

    def __contains__(self, user_id: object) -> bool:
        return user_id in self._users
