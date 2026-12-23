"""分層功能旗標（02 §2、§3.3）：介面（#118）與 DB 實作 `LayeredFlags`（#131）。"""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Literal, Protocol

from shield_ai.storage.audit import Change
from shield_ai.storage.flags import FlagRepo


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


FlagScope = Literal["global", "guild", "channel", "user"]


class LayeredFlags:
    """`Flags` 的 DB 實作，加上 `/admin`「功能與工具」頁、`/設定`「功能」頁要用的寫入 API。

    每次查詢都讀 DB，所以變更即時生效。寫入和稽核日誌在同一個交易裡
    （`storage.audit.add_audit`）。誰可以改哪一層（例如 Guild Admin 只能改自己的伺服器、
    使用者只能改自己）由呼叫端檢查。
    """

    def __init__(
        self,
        repo: FlagRepo,
        *,
        defaults: Mapping[str, bool],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """`defaults` 是 `config/default.yaml` 的 `flags`；沒列出的 key 預設開啟。"""
        self._repo = repo
        self._defaults = dict(defaults)
        self._clock = clock

    async def enabled(
        self, key: str, *, guild_id: int | None, channel_id: int | None, user_id: int | None
    ) -> bool:
        targets: list[tuple[str, int]] = [("global", 0)]
        for scope, scope_id in (("guild", guild_id), ("channel", channel_id), ("user", user_id)):
            if scope_id is not None:
                targets.append((scope, scope_id))
        values = await self._repo.values(key, targets)
        if not values.pop("global", self._defaults.get(key, True)):
            return False
        # 下層只能關閉：有任何一層設成關閉就是關閉，設成開啟等於沿用上層
        return all(values.values())

    async def set(
        self,
        scope: FlagScope,
        scope_id: int,
        key: str,
        enabled: bool | None,
        *,
        actor_id: int,
        reason: str | None,
    ) -> None:
        """設定某一層的開關；`enabled` 是 None 時刪除設定、沿用上層。`global` 的 `scope_id` 用 0。

        值沒有改變時不寫，也不留稽核。
        """
        change = Change(actor_id, "flag.set", f"{scope}:{scope_id}:{key}", reason)
        await self._repo.set(scope, scope_id, key, enabled, change=change, now=self._clock())
