"""背景迴圈：找出到期的任務，每種任務一次做一個（#586）。

- 提醒和排程各跑一個迴圈：排程可能要做好幾分鐘，提醒不能等它。

- 送出前先把 `next_run_at` 換成下一次：中途當機最多漏一次，不會重複。
- bot 停機錯過的：一次性的一律補做並註明原本的時間；重複的超過 1 小時就跳過，等下一次。
- 功能關閉、維護、不能使用 bot 的人：不動任務，恢復後照上一條處理。
- 日誌只記編號與種類，不記內容。
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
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
RUN = "run"
"""排程：時間到讓 Agent 做一次。"""

INTERVAL_S = 20
LATE = timedelta(minutes=5)
"""晚了這麼久以上，訊息要寫出原本的時間。"""
SKIP_AFTER = timedelta(hours=1)
RETRY = timedelta(minutes=5)
MAX_FAILURES = 3
MAX_DAILY_RUNS = 10
"""每人每天最多自動執行幾次排程（F15）。"""

REFUSED = "傳不了私訊給你"
FAILED = "連續 3 次傳送失敗"
ERRORS = "連續 3 次執行失敗"
ERROR = "執行失敗，原因寫在那次的卡片上"
CAPPED = f"當天的自動執行已經有 {MAX_DAILY_RUNS} 次"
INTERRUPTED = "執行到一半時出錯或 bot 重新啟動，不確定有沒有完成"


class Delivery(StrEnum):
    SENT = "sent"
    REFUSED = "refused"
    """對方不收私訊：重試也沒用。"""
    FAILED = "failed"
    """暫時的錯誤，可以重試。"""
    ERROR = "error"
    """做了但沒有成功，原因已經告訴使用者：等下一次，不重試（重試要再花一次模型的錢）。"""


Handler = Callable[[int, str, datetime | None], Awaitable[Delivery]]
"""`(使用者, 內容, 原本的時間)`；準時的時候沒有原本的時間。"""
Notice = Callable[[int, str], Awaitable[Delivery]]
"""`(使用者, 內容)`：私訊一段說明。"""


class Scheduler:
    def __init__(
        self,
        repo: ScheduledTaskRepo,
        access: AccessGate,
        flags: Flags,
        handlers: Mapping[str, Handler],
        notice: Notice,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._access = access
        self._flags = flags
        self._handlers = handlers
        self._notice = notice
        self._clock = clock

    async def run(self) -> None:
        await asyncio.gather(*(self._loop(kind) for kind in self._handlers))

    async def _loop(self, kind: str) -> None:
        while True:
            try:
                await self.tick(kind)
            except Exception as exc:
                log.error("scheduler_failed", kind=kind, error=type(exc).__name__)
            await asyncio.sleep(INTERVAL_S)

    async def tick(self, kind: str) -> None:
        # 同一種一次只做一個：這時還停在「正在做」的，一定是上次出錯或停機留下的
        if interrupted := await self._repo.pause_interrupted(kind, INTERRUPTED):
            log.warning("scheduled_tasks_interrupted", count=interrupted)
        for task in await self._repo.due(kind, self._clock()):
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
        if task.kind == RUN and await self._capped(task, now):
            log.info("scheduled_task_capped", task=task.id)
            await self._notice(task.user_id, f"🗓 {CAPPED}，這次沒有執行。\n{_quoted(task.prompt)}")
            if upcoming is None:
                await self._repo.pause(task.id, CAPPED)
            return
        result = await self._handlers[task.kind](
            task.user_id, task.prompt, task.next_run_at if late > LATE else None
        )
        log.info("scheduled_task_ran", task=task.id, kind=task.kind, result=result.value)
        if result is Delivery.SENT:
            await self._repo.finish(task.id, now)
        elif result is Delivery.ERROR:
            await self._errored(task, now, once=upcoming is None)
        elif result is Delivery.REFUSED:
            await self._repo.pause(task.id, REFUSED)
        elif task.failures + 1 >= MAX_FAILURES:
            await self._repo.pause(task.id, FAILED)
        else:
            await self._repo.retry(task.id, now + RETRY)

    async def _capped(self, task: ScheduledTask, now: datetime) -> bool:
        midnight = now.astimezone(zone(task.timezone)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        ran = await self._repo.ran_since(task.user_id, RUN, midnight.astimezone(UTC))
        return ran >= MAX_DAILY_RUNS

    async def _errored(self, task: ScheduledTask, now: datetime, *, once: bool) -> None:
        await self._repo.failed(task.id, now)
        if once:
            await self._repo.pause(task.id, ERROR)
        elif task.failures + 1 >= MAX_FAILURES:
            await self._repo.pause(task.id, ERRORS)
            await self._notice(
                task.user_id, f"⏸️ 這個排程{ERRORS}，已經暫停。\n{_quoted(task.prompt)}"
            )


def _quoted(prompt: str) -> str:
    return "\n".join(f"> {row}" for row in prompt.splitlines())
