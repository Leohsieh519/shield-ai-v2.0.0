"""`/無痕`：開啟期間不讀也不寫長期記憶與對話歷史，結束後什麼都不留（10 §6.2、11 §3.9）。

`/無痕` 切換的狀態只在記憶體：bot 重啟後回到預設。預設是關；在 `/設定` →「隱私」開了
「預設無痕」（或保留天數選「不保存」）的人預設是開（`set_default`，啟動時從 DB 載入）。
開啟期間每張卡片的頁尾都有「🕶 無痕模式」，少了它使用者就看得出已經關閉。
"""

from collections.abc import Iterable


class Incognito:
    def __init__(self, defaults: Iterable[int] = ()) -> None:
        self._defaults: set[int] = set(defaults)
        self._toggled: dict[int, bool] = {}

    def toggle(self, user_id: int) -> bool:
        """切換並回傳切換後是否為無痕。"""
        on = user_id not in self
        self._toggled[user_id] = on
        return on

    def set_default(self, user_id: int, on: bool) -> None:
        """`/設定` 改了預設：立即套用，蓋過之前用 `/無痕` 切換的狀態。"""
        if on:
            self._defaults.add(user_id)
        else:
            self._defaults.discard(user_id)
        self._toggled.pop(user_id, None)

    def __contains__(self, user_id: object) -> bool:
        if isinstance(user_id, int) and user_id in self._toggled:
            return self._toggled[user_id]
        return user_id in self._defaults
