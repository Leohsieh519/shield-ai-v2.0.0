"""分層功能旗標的介面（02 §2、§3.3，#118）。實作在之後的 Issue。"""

from typing import Protocol


class Flags(Protocol):
    async def enabled(
        self, key: str, *, guild_id: int | None, channel_id: int | None, user_id: int | None
    ) -> bool:
        """功能或工具 `key` 在這個地方、對這位使用者是否開啟。

        分層由上到下：`config/default.yaml` 的預設 → 全域（`flags` 的 `global`）
        → 伺服器 → 頻道 → 使用者（`/設定` →「功能」）。不需要的層級傳 None。

        - **上層關閉就是關閉**：全域關掉的，伺服器、頻道、使用者都打不開。
        - 下層**只能把上層開的關掉**，不能打開上層關掉的（02 §2）。
          也就是：全域（沒有設定就用預設值）開啟，而且下面每一層都沒有關閉，才回傳 True。
        - 變更即時生效、不需要重啟；寫入時要經過 `Audit.record`。
        """
        ...
