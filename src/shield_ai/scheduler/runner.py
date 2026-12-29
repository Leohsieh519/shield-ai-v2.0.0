"""背景迴圈：找出到期的任務，每種任務一次做一個（#586）。

- 提醒和排程各跑一個迴圈：排程可能要做好幾分鐘，提醒不能等它。

- 送出前先把 `next_run_at` 換成下一次：中途當機最多漏一次，不會重複。
- bot 停機錯過的：一次性的一律補做並註明原本的時間；重複的超過 1 小時就跳過，等下一次。
- 功能關閉、維護、不能使用 bot 的人：不動任務，恢復後照上一條處理。
- 重複的排程每 30 天要續一次：到期前 3 天問，沒續就暫停、不刪除。
- 監看晚了照樣做一次；連續讀不到、判斷不了或傳不出通知，合計 10 次才暫停，
  來源暫時停擺很常見。
- 日誌只記編號與種類，不記內容。
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import structlog

from shield_ai.control.access import AccessGate
from shield_ai.control.flags import Flags
from shield_ai.control.quotas import DAILY_RUNS, NO_LIMIT
from shield_ai.scheduler.rule import Rule, zone
from shield_ai.storage.scheduled_tasks import PAUSED, ScheduledTask, ScheduledTaskRepo

log = structlog.get_logger(__name__)

FLAG = "proactive"
REMIND = "remind"
RUN = "run"
"""排程：時間到讓 Agent 做一次。"""
WATCH = "watch"
"""監看：定期讀一個來源，有變化才判斷要不要通知（`watch.py`）。"""
MAX_WATCH_FAILURES = 10

INTERVAL_S = 20
LATE = timedelta(minutes=5)
"""晚了這麼久以上，訊息要寫出原本的時間。"""
SKIP_AFTER = timedelta(hours=1)
RETRY = timedelta(minutes=5)
MAX_FAILURES = 3

RENEW_EVERY = timedelta(days=30)
ASK_BEFORE = timedelta(days=3)

REFUSED = "傳不了私訊給你"
FAILED = "連續 3 次傳送失敗"
ERRORS = "連續 3 次執行失敗"
WATCH_ERRORS = "連續 10 次讀不到來源、沒辦法判斷或傳不出通知"
ERROR = "執行失敗，原因寫在那次的卡片上"
CAPPED = "當天自動執行的次數已經到上限"
EXPIRED = "超過 30 天沒有續期"
INTERRUPTED = "執行到一半時出錯或 bot 重新啟動，不確定有沒有完成"


class Delivery(StrEnum):
    SENT = "sent"
    REFUSED = "refused"
    """對方不收私訊：重試也沒用。"""
    FAILED = "failed"
    """暫時的錯誤，可以重試。"""
    ERROR = "error"
    """做了但沒有成功，原因已經告訴使用者：等下一次，不重試（重試要再花一次模型的錢）。"""
    SKIPPED = "skipped"
    """這次沒有真的做（勿擾時段、全站預算用完）：不算成功，也不算失敗。"""


Handler = Callable[[ScheduledTask, datetime | None], Awaitable[Delivery]]
"""`(任務, 原本的時間)`；準時的時候沒有原本的時間。"""
Notice = Callable[[int, str], Awaitable[Delivery]]
"""`(使用者, 內容)`：私訊一段說明。"""
AskRenewal = Callable[[int, int, str, datetime], Awaitable[Delivery]]
"""`(使用者, 任務編號, 內容, 期限)`：私訊問要不要續。"""


class Scheduler:
    def __init__(
        self,
        repo: ScheduledTaskRepo,
        access: AccessGate,
        flags: Flags,
        handlers: Mapping[str, Handler],
        notice: Notice,
        ask_renewal: AskRenewal,
        limit: Callable[[int, str], Awaitable[int]],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._access = access
        self._flags = flags
        self._handlers = handlers
        self._notice = notice
        self._ask_renewal = ask_renewal
        self._limit = limit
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
        if kind == RUN:
            await self._check_renewals()
        for task in await self._repo.due(kind, self._clock()):
            try:
                await self._run(task)
            except Exception as exc:
                # 一個任務出錯不影響其他人的
                log.error("scheduled_task_error", task=task.id, error=type(exc).__name__)

    async def _allowed(self, user_id: int) -> bool:
        if not await self._flags.enabled(FLAG, guild_id=None, channel_id=None, user_id=user_id):
            return False
        # 在私訊執行，沒有伺服器與頻道可以檢查
        return (await self._access.check(user_id, None, 0)).allowed

    async def _check_renewals(self) -> None:
        now = self._clock()
        await self._repo.expire(now, EXPIRED)
        for task in await self._repo.to_renew(now + ASK_BEFORE):
            try:
                if not await self._allowed(task.user_id):
                    continue
                # 停機或暫時不能使用而晚問的，一樣給滿 3 天
                renew_by = max(task.renew_by, now + ASK_BEFORE)
                result = await self._ask_renewal(task.user_id, task.id, task.prompt, renew_by)
                if result is Delivery.SENT:
                    await self._repo.renewal_asked(task.id, now, renew_by)
                elif result is Delivery.REFUSED:
                    await self._repo.pause(task.id, REFUSED)
            except Exception as exc:
                log.error("task_renewal_error", task=task.id, error=type(exc).__name__)

    async def renew(self, user_id: int, task_id: int) -> tuple[datetime, bool] | None:
        """續 30 天，回傳新的期限、續完是不是還暫停著；不是本人的或已經刪除時是 None。
        到期暫停的同時恢復執行，其他原因暫停的不動。"""
        now = self._clock()
        task = next((t for t in await self._repo.owned(user_id) if t.id == task_id), None)
        if task is None or not await self._repo.renew(user_id, task_id, now + RENEW_EVERY):
            return None
        upcoming = Rule.model_validate(task.rule).next_after(now, zone(task.timezone))
        if upcoming is not None:
            await self._repo.resume(task_id, EXPIRED, upcoming)
        paused = any(
            t.id == task_id and t.status == PAUSED for t in await self._repo.owned(user_id)
        )
        return now + RENEW_EVERY, paused

    async def _run(self, task: ScheduledTask) -> None:
        if not await self._allowed(task.user_id):
            return
        now = self._clock()
        late = now - task.next_run_at
        upcoming = Rule.model_validate(task.rule).next_after(now, zone(task.timezone))
        if not await self._repo.claim(task, upcoming):
            return  # 剛剛被使用者刪除或暫停
        if upcoming is not None and late > SKIP_AFTER and task.kind != WATCH:
            log.info("scheduled_task_skipped", task=task.id, kind=task.kind)
            return
        if task.kind == RUN and await self._capped(task, now):
            log.info("scheduled_task_capped", task=task.id)
            await self._notice(task.user_id, f"🗓 {CAPPED}，這次沒有執行。\n{_quoted(task.prompt)}")
            if upcoming is None:
                await self._repo.pause(task.id, CAPPED)
            return
        result = await self._handlers[task.kind](task, task.next_run_at if late > LATE else None)
        log.info("scheduled_task_ran", task=task.id, kind=task.kind, result=result.value)
        if result is Delivery.SKIPPED:
            return
        if result is Delivery.SENT:
            await self._repo.finish(task.id, now)
        elif result is Delivery.ERROR:
            await self._errored(task, now, once=upcoming is None)
        elif result is Delivery.REFUSED:
            await self._repo.pause(task.id, REFUSED)
        elif task.failures + 1 >= (MAX_WATCH_FAILURES if task.kind == WATCH else MAX_FAILURES):
            # 監看的次數和讀不到、判斷不了合計，不能只傳不出去一次就說是連續 3 次
            await self._repo.pause(task.id, WATCH_ERRORS if task.kind == WATCH else FAILED)
        else:
            await self._repo.retry(task.id, now + RETRY)

    async def _capped(self, task: ScheduledTask, now: datetime) -> bool:
        limit = await self._limit(task.user_id, DAILY_RUNS)
        if limit == NO_LIMIT:
            return False
        midnight = now.astimezone(zone(task.timezone)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        ran = await self._repo.ran_since(task.user_id, RUN, midnight.astimezone(UTC))
        return ran >= limit

    async def _errored(self, task: ScheduledTask, now: datetime, *, once: bool) -> None:
        await self._repo.failed(task.id, now)
        if once:
            await self._repo.pause(task.id, ERROR)
            return
        watching = task.kind == WATCH
        most = MAX_WATCH_FAILURES if watching else MAX_FAILURES
        why = WATCH_ERRORS if watching else ERRORS
        if task.failures + 1 >= most:
            await self._repo.pause(task.id, why)
            await self._notice(task.user_id, f"⏸️ 這個任務{why}，已經暫停。\n{_quoted(task.prompt)}")


def _quoted(prompt: str) -> str:
    return "\n".join(f"> {row}" for row in prompt.splitlines())
