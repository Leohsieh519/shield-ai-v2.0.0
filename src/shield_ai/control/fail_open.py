"""審查 fail-open（02 §4.3、#132）：審查服務無法使用時，Owner 可以暫時改成放行。

狀態存在 `runtime_settings` 的 `moderation_fail_open`，值是 `{"until": ISO 時間, "reason": 原因}`；
沒設定、值是 `None`、或 `until` 已經過了，都是 fail-closed（預設）。**到期在讀取時比對**，
不用排程；到期恢復不寫稽核（沒有人做操作），開啟與提前恢復都和稽核同一個交易。

只放行「審查服務無法使用」（`ModerationUnavailable`）：審查正常判定為擋下的照擋，
這由 `Moderator` 保證（只有所有審查模型都失敗時才問這裡）。

稽核的 action：開啟 `moderation.fail_open`、提前恢復 `moderation.fail_closed`，
target 是 `runtime:moderation_fail_open`。誰能操作（只限 Owner）由呼叫端檢查。
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from shield_ai.storage.access import AccessRepo
from shield_ai.storage.audit import Change

log = structlog.get_logger(__name__)

FAIL_OPEN = "moderation_fail_open"
MAX_HOURS = 24
"""最長 24 小時（02 §4.3）。"""
ACTION_OPEN = "moderation.fail_open"
ACTION_CLOSED = "moderation.fail_closed"


@dataclass(frozen=True, slots=True)
class FailOpen:
    until: datetime
    reason: str


class ModerationFailOpen:
    def __init__(
        self,
        repo: AccessRepo,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._clock = clock

    async def status(self) -> FailOpen | None:
        """目前有效的 fail-open；沒開、已到期、值看不懂時是 None。讀 DB 失敗會丟例外。"""
        return self._parse((await self._repo.runtime([FAIL_OPEN])).get(FAIL_OPEN))

    def _parse(self, value: Any) -> FailOpen | None:
        if not isinstance(value, dict):
            return None
        try:
            until = datetime.fromisoformat(value["until"])
            reason = str(value["reason"])
        except (KeyError, TypeError, ValueError):
            return None
        # 沒有時區的時間不知道是哪一區，不採用
        if until.tzinfo is None or until <= self._clock():
            return None
        return FailOpen(until, reason)

    async def active(self) -> bool:
        """`Moderator` 在所有審查模型都失敗時問的。**讀不到狀態一律 fail-closed。**"""
        try:
            return await self.status() is not None
        except Exception as exc:
            log.error("moderation_fail_open_unreadable", error=type(exc).__name__)
            return False

    async def enable(self, hours: int, *, actor_id: int, reason: str) -> FailOpen:
        """開啟（已經開著時改成新的到期時間與原因）。`hours` 要在 1 到 `MAX_HOURS`，原因必填。"""
        reason = reason.strip()
        if not 1 <= hours <= MAX_HOURS:
            raise ValueError(f"時數要在 1 到 {MAX_HOURS} 之間")
        if not reason:
            raise ValueError("要填原因")
        now = self._clock()
        found = FailOpen(now + timedelta(hours=hours), reason)
        await self._repo.set_runtime(
            FAIL_OPEN,
            {"until": found.until.isoformat(), "reason": reason},
            change=Change(actor_id, ACTION_OPEN, f"runtime:{FAIL_OPEN}", reason),
            now=now,
        )
        return found

    async def disable(self, *, actor_id: int) -> bool:
        """提前恢復 fail-closed；本來就沒開（或已到期）時不寫，回傳 False。"""
        return await self._repo.set_runtime(
            FAIL_OPEN,
            None,
            change=Change(actor_id, ACTION_CLOSED, f"runtime:{FAIL_OPEN}", None),
            now=self._clock(),
            only_if=lambda value: self._parse(value) is not None,
        )
