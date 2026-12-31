"""建立與編輯提醒、排程與監看（#586、#703）：`schedule_task` 工具與 `/任務` 共用同一套檢查。

不能建立的原因同時給模型和使用者看，所以寫成兩邊都讀得懂的說明。
"""

import datetime as dt
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from shield_ai.control.access import AccessGate
from shield_ai.control.quotas import MAX_REMINDERS, MAX_SCHEDULES, NO_LIMIT, WATCH_MINUTES
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import Profile, ProfileStore
from shield_ai.scheduler.rule import TAIPEI, Rule, zone
from shield_ai.scheduler.runner import REMIND, RENEW_EVERY, RUN, WATCH
from shield_ai.scheduler.source import Source
from shield_ai.storage.scheduled_tasks import PAUSED, ScheduledTaskRepo

NAMES = {REMIND: "提醒", RUN: "排程", WATCH: "監看"}
LIMIT_KEYS = {REMIND: MAX_REMINDERS, RUN: MAX_SCHEDULES, WATCH: MAX_SCHEDULES}
TOGETHER = {REMIND: (REMIND,), RUN: (RUN, WATCH), WATCH: (RUN, WATCH)}
"""排程和監看合計（F15）。"""

INCOGNITO = "無痕模式開啟中，不能保存提醒、排程或監看。先用 `/無痕` 關閉再試。"
NO_DM = "目前不允許 bot 私訊，結果送不到。先到 `/設定` →「🔔 通知」允許私訊。"
NO_ACCESS = "目前不能在私訊使用 bot，結果送不到，所以不能建立。"
PAST = "那個時間已經過了。請確認日期與時間。"
CHANGED = "這個任務正在執行，或已經結束、刪除了，沒有儲存。"

TaskLimit = Callable[[int, str], Awaitable[int]]
"""`(user_id, 配額 key)` → 上限，0 = 不限制；監看是最短幾分鐘（`TrialQuota.task_limit`）。"""


def full(kind: str, limit: int) -> str:
    names = "加".join(NAMES[k] for k in TOGETHER[kind])
    return f"{names}最多 {limit} 個，已經到上限了。先取消不需要的（`/任務`）。"


@dataclass(frozen=True, slots=True)
class Booked:
    id: int
    at: dt.datetime
    """第一次的時間。"""


class Booking:
    def __init__(
        self,
        repo: ScheduledTaskRepo,
        access: AccessGate,
        incognito: Incognito,
        profiles: ProfileStore,
        limit: TaskLimit,
        *,
        clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        self._repo = repo
        self._access = access
        self._incognito = incognito
        self._profiles = profiles
        self._limit = limit
        self.clock = clock

    async def profile(self, user_id: int) -> Profile:
        return await self._profiles.get(user_id)

    async def shortest(self, user_id: int) -> int:
        """監看最短幾分鐘一次。"""
        return await self._limit(user_id, WATCH_MINUTES)

    async def refusal(self, user_id: int, kind: str) -> str | None:
        """現在不能建立的原因；可以建立時是 None。"""
        if user_id in self._incognito:
            return INCOGNITO
        if (await self.profile(user_id)).allow_dm is False:
            return NO_DM
        # 時間到時用同一個條件檢查（`runner.py`）：現在就過不了的不要建立
        if not (await self._access.check(user_id, None, 0)).allowed:
            return NO_ACCESS
        limit = await self._limit(user_id, LIMIT_KEYS[kind])
        if limit != NO_LIMIT and await self._repo.count(user_id, TOGETHER[kind]) >= limit:
            return full(kind, limit)
        return None

    async def create(
        self,
        user_id: int,
        kind: str,
        text: str,
        rule: Rule,
        *,
        source: Source | None = None,
        seen: str | None = None,
    ) -> Booked | str:
        """建立並回傳編號；不能建立時回傳原因。時區用個人設定的。

        監看要給 `source` 和目前的內容 `seen`：從這裡開始比對。"""
        if reason := await self.refusal(user_id, kind):
            return reason
        timezone = (await self.profile(user_id)).timezone or TAIPEI
        now = self.clock()
        at = rule.next_after(now, zone(timezone))
        if at is None:
            return PAST
        renew_by = now + RENEW_EVERY if renews(kind, rule) else None
        data = rule.model_dump(mode="json")
        task_id = await self._repo.add(
            user_id,
            kind,
            text,
            data,
            timezone,
            at,
            now,
            renew_by,
            source.model_dump() if source else None,
            seen,
        )
        return Booked(task_id, at)

    async def edit(self, user_id: int, task_id: int, text: str | None, rule: Rule) -> str | None:
        """改本人的任務，`text` 是 None 時內容不變；不能改時回傳原因。

        時區照建立時的。時間沒改就照原本的下一次；已暫停的改完仍然是暫停。"""
        if user_id in self._incognito:
            return INCOGNITO
        task = next((t for t in await self._repo.owned(user_id) if t.id == task_id), None)
        if task is None or (task.status != PAUSED and task.next_run_at is None):
            return CHANGED
        same = rule == Rule.model_validate(task.rule)
        if rule.every is not None and not same:
            shortest = await self.shortest(user_id)
            if rule.every < shortest:
                return f"監看目前最短每 {shortest} 分鐘一次，沒有儲存。"
        at = rule.next_after(self.clock(), zone(task.timezone))
        if at is None:
            return PAST
        if same and task.status != PAUSED and task.next_run_at is not None:
            at = task.next_run_at
        done = await self._repo.edit_owned(
            user_id, task, text or task.prompt, rule.model_dump(mode="json"), at
        )
        return None if done else CHANGED


def renews(kind: str, rule: Rule) -> bool:
    """重複的排程與監看要續期（F15）：忘記取消的不會一直花錢。"""
    return kind != REMIND and rule.date is None
