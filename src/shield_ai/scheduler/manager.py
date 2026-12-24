"""使用者自己管理提醒與排程：列出、暫停、繼續、刪除（`/任務`，#586）。

每個操作都帶使用者 ID，條件寫在 SQL 裡：不是本人的一律當作不存在。
"""

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from enum import Enum

from shield_ai.control.flags import Flags
from shield_ai.scheduler.booking import Booking
from shield_ai.scheduler.rule import Rule, zone
from shield_ai.scheduler.runner import FLAG, RENEW_EVERY
from shield_ai.storage.scheduled_tasks import PAUSED, ScheduledTaskRepo, TaskInfo

BY_USER = "你按了暫停"


class Resumed(Enum):
    OK = "ok"
    GONE = "gone"
    """已經刪除、做完，或不是本人的。"""
    PAST = "past"
    """一次性的時間已經過了，沒有下一次。"""


class TaskManager:
    def __init__(
        self,
        repo: ScheduledTaskRepo,
        flags: Flags,
        booking: Booking,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._flags = flags
        self.booking = booking
        self._clock = clock

    async def enabled(self, user_id: int) -> bool:
        """關閉時（全域，或自己在 `/設定` 關掉）任務留著但不執行。"""
        return await self._flags.enabled(FLAG, guild_id=None, channel_id=None, user_id=user_id)

    async def listed(self, user_id: int) -> Sequence[TaskInfo]:
        return await self._repo.owned(user_id)

    async def pause(self, user_id: int, task_id: int) -> bool:
        """正在做的一次性任務不能暫停：做完就會刪掉。"""
        return await self._repo.pause_owned(user_id, task_id, BY_USER)

    async def resume(self, user_id: int, task_id: int) -> Resumed:
        """下一次從現在算，不補做暫停期間錯過的；要續期的同時重新算 30 天。"""
        now = self._clock()
        task = next((t for t in await self._repo.owned(user_id) if t.id == task_id), None)
        if task is None or task.status != PAUSED:
            return Resumed.GONE
        upcoming = Rule.model_validate(task.rule).next_after(now, zone(task.timezone))
        if upcoming is None:
            return Resumed.PAST
        renew_by = None if task.renew_by is None else now + RENEW_EVERY
        done = await self._repo.resume_owned(user_id, task_id, upcoming, renew_by)
        return Resumed.OK if done else Resumed.GONE

    async def delete(self, user_id: int, task_id: int) -> bool:
        return await self._repo.delete(user_id, task_id)
