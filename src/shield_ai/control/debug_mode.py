"""除錯模式（02 §3.0、§6、#132）：Owner 在時效內查看單一使用者的對話。

狀態與查看都在 `storage/debug.py`（同一個交易寫稽核）；這裡管時效與輸入驗證。
稽核的 action：`debug.on`、`debug.off`、`debug.view`，target `user:<id>`，不含對話原文。
誰能操作（只限 Owner）由呼叫端檢查，**每次**查看都要查。
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from shield_ai.storage.debug import DebugPage, DebugRepo, DebugSession

MAX_HOURS = 24
DEFAULT_HOURS = 1


class DebugMode:
    def __init__(
        self,
        repo: DebugRepo,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._clock = clock

    async def active(self) -> list[DebugSession]:
        """目前開著的除錯模式；到期的不算。讀 DB 失敗會丟例外。"""
        return await self._repo.active(self._clock())

    async def enable(self, user_id: int, hours: int, *, actor_id: int, reason: str) -> DebugSession:
        """`hours` 要在 1 到 `MAX_HOURS`，原因必填。"""
        reason = reason.strip()
        if not 1 <= hours <= MAX_HOURS:
            raise ValueError(f"時數要在 1 到 {MAX_HOURS} 之間")
        if not reason:
            raise ValueError("要填原因")
        now = self._clock()
        until = now + timedelta(hours=hours)
        await self._repo.enable(user_id, until, reason, actor_id=actor_id, now=now)
        return DebugSession(user_id, until, reason)

    async def disable(self, user_id: int, *, actor_id: int) -> bool:
        return await self._repo.disable(user_id, actor_id=actor_id, now=self._clock())

    async def view(
        self, user_id: int, *, conversation_id: int | None, page: int, actor_id: int
    ) -> DebugPage | None:
        """沒開、已到期、值看不懂時是 `None`；讀取或稽核失敗丟例外（呼叫端當成不給看）。"""
        return await self._repo.view(
            user_id,
            conversation_id=conversation_id,
            page=page,
            actor_id=actor_id,
            now=self._clock(),
        )
