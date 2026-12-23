"""背景迴圈：找出到期的任務，一次做一個（#586）。

- 送出前先把 `next_run_at` 換成下一次：中途當機最多漏一次，不會重複。
- bot 停機錯過的：一次性的一律補做並註明原本的時間；重複的超過 1 小時就跳過，等下一次。
- 功能關閉、維護、不能使用 bot 的人：不動任務，恢復後照上一條處理。
- 日誌只記編號與種類，不記內容。
"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import structlog

from shield_ai.control.access import AccessGate
from shield_ai.control.flags import Flags
from shield_ai.scheduler.rule import Rule, zone
from shield_ai.storage.scheduled_tasks import ScheduledTask, ScheduledTaskRepo

log = structlog.get_logger(__name__)

FLAG = "proactive"
REMIND = "remind"

INTERVAL_S = 20
LATE = timedelta(minutes=5)
"""晚了這麼久以上，訊息要寫出原本的時間。"""
SKIP_AFTER = timedelta(hours=1)
RETRY = timedelta(minutes=5)
MAX_FAILURES = 3

REFUSED = "傳不了私訊給你"
FAILED = "連續 3 次傳送失敗"
INTERRUPTED = "執行到一半時出錯或 bot 重新啟動，不確定有沒有完成"


class Delivery(StrEnum):
    SENT = "sent"
    REFUSED = "refused"
    """對方不收私訊：重試也沒用。"""
    FAILED = "failed"
    """暫時的錯誤，可以重試。"""


Remind = Callable[[int, str, datetime | None], Awaitable[Delivery]]
"""`(使用者, 內容, 原本的時間)`；準時的時候沒有原本的時間。"""


class Scheduler:
    def __init__(
        self,
        repo: ScheduledTaskRepo,
        access: AccessGate,
        flags: Flags,
        remind: Remind,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._access = access
        self._flags = flags
        self._remind = remind
        self._clock = clock

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as exc:
                log.error("scheduler_failed", error=type(exc).__name__)
            await asyncio.sleep(INTERVAL_S)

    async def tick(self) -> None:
        # 一次只做一個：這時還停在「正在做」的，一定是上次出錯或停機留下的
        if interrupted := await self._repo.pause_interrupted(INTERRUPTED):
            log.warning("scheduled_tasks_interrupted", count=interrupted)
        for task in await self._repo.due(self._clock()):
            try:
                await self._run(task)
            except Exception as exc:
                # 一個任務出錯不影響其他人的
                log.error("scheduled_task_error", task=task.id, error=type(exc).__name__)

    async def _run(self, task: ScheduledTask) -> None:
        if not await self._flags.enabled(
            FLAG, guild_id=None, channel_id=None, user_id=task.user_id
        ):
            return
        # 在私訊執行，沒有伺服器與頻道可以檢查
        if not (await self._access.check(task.user_id, None, 0)).allowed:
            return
        now = self._clock()
        late = now - task.next_run_at
        upcoming = Rule.model_validate(task.rule).next_after(now, zone(task.timezone))
        if not await self._repo.claim(task, upcoming):
            return  # 剛剛被使用者刪除或暫停
        if upcoming is not None and late > SKIP_AFTER:
            log.info("scheduled_task_skipped", task=task.id, kind=task.kind)
            return
        result = await self._remind(
            task.user_id, task.prompt, task.next_run_at if late > LATE else None
        )
        log.info("scheduled_task_ran", task=task.id, kind=task.kind, result=result.value)
        if result is Delivery.SENT:
            await self._repo.finish(task.id, now)
        elif result is Delivery.REFUSED:
            await self._repo.pause(task.id, REFUSED)
        elif task.failures + 1 >= MAX_FAILURES:
            await self._repo.pause(task.id, FAILED)
        else:
            await self._repo.retry(task.id, now + RETRY)
