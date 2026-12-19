"""哪些工具呼叫要使用者核准（07 §7、02 §3.3、10 §3，#279）：介面與 DB 實作。"""

from typing import Protocol

from shield_ai.storage.flags import FlagRepo
from shield_ai.tools.base import Risk

PREFIX = "require_approval:"
"""`flags` 表的 key 前綴：`require_approval:<工具名稱>` 在 `global`、`guild` 兩層。"""
WRITE_KEY = f"{PREFIX}@write"
"""`user` 層：使用者在 `/設定` →「功能」選「`WRITE` 等級的操作執行前也先問我」。"""


class ApprovalPolicy(Protocol):
    async def required(
        self, tool: str, risk: Risk, *, guild_id: int | None, channel_id: int | None, user_id: int
    ) -> bool:
        """這次呼叫 `tool` 執行前是否要使用者核准。

        **只能更嚴、不能更鬆**：`DANGEROUS` 一律要；其他工具任何一層要求就要核准，
        下層與使用者都不能取消上層的要求（和 `Flags` 相反：`Flags` 是任何一層關就關）。
        """
        ...


class LayeredApproval:
    """`ApprovalPolicy` 的 DB 實作：讀 `flags` 表的 `require_approval:` key。

    值是 True 才算要求；設成 False 和沒設定一樣（不能取消別層的要求）。
    寫入沿用 `LayeredFlags.set`（同一張表、同一套稽核）。
    """

    def __init__(self, repo: FlagRepo) -> None:
        self._repo = repo

    async def required(
        self, tool: str, risk: Risk, *, guild_id: int | None, channel_id: int | None, user_id: int
    ) -> bool:
        if risk is Risk.DANGEROUS:
            return True
        # 風險等級覆寫只有全域與伺服器兩層，不做頻道層（#279 第 3 點）
        targets = [("global", 0)] + ([("guild", guild_id)] if guild_id is not None else [])
        if any((await self._repo.values(f"{PREFIX}{tool}", targets)).values()):
            return True
        if risk is Risk.WRITE:
            return any((await self._repo.values(WRITE_KEY, [("user", user_id)])).values())
        return False
