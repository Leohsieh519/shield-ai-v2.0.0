"""`/無痕`：開啟期間不讀也不寫長期記憶與對話歷史，結束後什麼都不留（10 §6.2、11 §3.9）。

狀態只在記憶體：bot 重啟後回到預設（`/設定` →「隱私」的「預設開啟無痕」，10 §3）。
開啟期間每張卡片的頁尾都有「🕶 無痕模式」，少了它使用者就看得出已經關閉。
"""

from collections.abc import Iterable


class Incognito:
    def __init__(self, defaults: Iterable[int] = ()) -> None:
        """`defaults` 是預設開啟無痕的使用者（啟動時從 `user_profiles` 讀）。"""
        self._defaults = set(defaults)
        self._chosen: dict[int, bool] = {}
        """這次啟動後用 `/無痕` 切換過的使用者。"""

    def toggle(self, user_id: int) -> bool:
        """切換並回傳切換後是否為無痕。"""
        on = user_id not in self
        self._chosen[user_id] = on
        return on

    def set_default(self, user_id: int, on: bool) -> None:
        """`/設定` 改了預設：立刻照新的預設，蓋掉這次啟動後的切換。"""
        self._chosen.pop(user_id, None)
        if on:
            self._defaults.add(user_id)
        else:
            self._defaults.discard(user_id)

    def drop_default(self, user_id: int) -> None:
        """刪除我的所有資料：設定刪掉了，預設無痕也跟著取消；自己用 `/無痕` 切換的不動（#551）。"""
        self._defaults.discard(user_id)

    def __contains__(self, user_id: object) -> bool:
        if not isinstance(user_id, int):
            return False
        return self._chosen.get(user_id, user_id in self._defaults)
