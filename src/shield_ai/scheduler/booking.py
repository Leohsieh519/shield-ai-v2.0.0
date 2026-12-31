"""建立提醒、排程與監看（#586）：`schedule_task` 工具與 `/任務` 的每日簡報範本共用同一套檢查。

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
from shield_ai.storage.scheduled_tasks import ScheduledTaskRepo

NAMES = {REMIND: "提醒", RUN: "排程", WATCH: "監看"}
LIMIT_KEYS = {REMIND: MAX_REMINDERS, RUN: MAX_SCHEDULES, WATCH: MAX_SCHEDULES}
TOGETHER = {REMIND: (REMIND,), RUN: (RUN, WATCH), WATCH: (RUN, WATCH)}
"""排程和監看合計（F15）。"""

INCOGNITO = "無痕模式開啟中，不能保存提醒、排程或監看。先用 `/無痕` 關閉再試。"
NO_DM = "目前不允許 bot 私訊，結果送不到。先到 `/設定` →「🔔 通知」允許私訊。"
NO_ACCESS = "目前不能在私訊使用 bot，結果送不到，所以不能建立。"
PAST = "那個時間已經過了。請確認日期與時間。"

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


def renews(kind: str, rule: Rule) -> bool:
    """重複的排程與監看要續期（F15）：忘記取消的不會一直花錢。"""
    return kind != REMIND and rule.date is None
