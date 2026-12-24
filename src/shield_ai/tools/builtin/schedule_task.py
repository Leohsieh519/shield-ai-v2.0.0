"""`schedule_task`：建立提醒（#586）。共用的規則見 `tasks.py`。

建立前一定要本人確認（`ToolSpec.confirm`，F15）：避免模型聽錯時間，也避免網頁或檔案裡的文字
替使用者建立長期任務。確認卡和真的建立時各算一次時間。
"""

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Self

from pydantic import BaseModel, Field, model_validator

from shield_ai.control.access import AccessGate
from shield_ai.memory.incognito import Incognito
from shield_ai.memory.profile import ProfileStore
from shield_ai.scheduler import FLAG, REMIND, Rule, zone
from shield_ai.scheduler.rule import TAIPEI
from shield_ai.storage.scheduled_tasks import ScheduledTaskRepo
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.builtin.memory import profile_of
from shield_ai.tools.builtin.tasks import GROUP, KEYWORDS, MAX_REMINDERS, MAX_TEXT, when

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAX_MINUTES = 60 * 24 * 7

INCOGNITO = "使用者開啟了無痕模式，不能保存提醒。請告訴使用者先用 /無痕 關閉再試。"
NO_DM = "使用者不允許 bot 私訊，提醒送不到。請告訴使用者先到 /設定 →「🔔 通知」允許私訊。"
NO_ACCESS = "使用者目前不能在私訊使用 bot，提醒送不到，所以不能建立。"
FULL = f"提醒已經有 {MAX_REMINDERS} 個，到上限了。請使用者先取消不需要的。"
PAST = "那個時間已經過了。請確認日期與時間後再呼叫。"
KEPT = "-# 時間到會私訊你。內容會保存到送出或你取消為止。"


class ScheduleTaskArgs(BaseModel):
    text: str = Field(
        min_length=1,
        max_length=MAX_TEXT,
        description="What to remind the user about, in their language, without the time",
    )
    repeat: Literal["once", "daily", "weekly"]
    after_minutes: int | None = Field(
        default=None,
        ge=1,
        le=MAX_MINUTES,
        description="Only for once: minutes from now. Use it for relative times ('in 2 hours') "
        "instead of working out the clock time",
    )
    date: dt.date | None = Field(default=None, description="Only for once: YYYY-MM-DD")
    time: dt.time | None = Field(
        default=None, description="24-hour HH:MM in the user's own time zone"
    )
    weekdays: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] = Field(
        default_factory=list, description="Only for weekly"
    )

    @model_validator(mode="after")
    def _complete(self) -> Self:
        if self.after_minutes is not None:
            if self.repeat != "once" or self.date or self.time or self.weekdays:
                raise ValueError("after_minutes 只能和 repeat=once 一起用，不要再填日期或時間")
            return self
        if self.time is None:
            raise ValueError("要填 time（或 after_minutes）")
        if (self.repeat == "once") != (self.date is not None):
            raise ValueError("repeat=once 要填 date，其他不能填")
        if (self.repeat == "weekly") != bool(self.weekdays):
            raise ValueError("repeat=weekly 要填 weekdays，其他不能填")
        return self


@dataclass(frozen=True, slots=True)
class _Plan:
    rule: Rule
    timezone: str
    at: dt.datetime


def make_schedule_task(
    repo: ScheduledTaskRepo,
    access: AccessGate,
    incognito: Incognito,
    profiles: ProfileStore | None = None,
    *,
    clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
) -> ToolSpec:
    async def plan(args: ScheduleTaskArgs, ctx: ToolContext) -> _Plan | str:
        """算出時間；不能建立時回傳原因。"""
        user_id = ctx.user.id
        if user_id in incognito:
            return INCOGNITO
        profile = await profile_of(profiles, user_id)
        if profile.allow_dm is False:
            return NO_DM
        # 時間到時用同一個條件檢查（`scheduler/runner.py`）：現在就過不了的不要建立
        if not (await access.check(user_id, None, 0)).allowed:
            return NO_ACCESS
        if await repo.count(user_id, REMIND) >= MAX_REMINDERS:
            return FULL
        timezone = profile.timezone or TAIPEI
        tz = zone(timezone)
        now = clock()
        if args.after_minutes is not None:
            local = (now + dt.timedelta(minutes=args.after_minutes)).astimezone(tz)
            rule = Rule(date=local.date(), time=local.time().replace(microsecond=0))
        else:
            assert args.time is not None  # `_complete` 檢查過
            time = args.time.replace(tzinfo=None)
            weekdays = tuple(sorted({DAYS.index(d) for d in args.weekdays}))
            rule = Rule(date=args.date, time=time, weekdays=weekdays)
        at = rule.next_after(now, tz)
        return PAST if at is None else _Plan(rule, timezone, at)

    async def confirm(args: ScheduleTaskArgs, ctx: ToolContext) -> ToolResult:
        planned = await plan(args, ctx)
        if isinstance(planned, str):
            return ToolResult(planned, is_error=True)
        quoted = "\n".join(f"> {row}" for row in args.text.splitlines())
        stamp = int(planned.at.timestamp())
        if args.after_minutes is not None:
            time = f"按下確認後 {args.after_minutes} 分鐘，只有一次"
        else:
            time = f"{when(planned.rule, planned.at, planned.timezone)}\n**下一次**：<t:{stamp}:R>"
        return ToolResult(f"### ⏰ 建立這個提醒嗎？\n{quoted}\n**時間**：{time}\n{KEPT}")

    async def schedule_task(args: ScheduleTaskArgs, ctx: ToolContext) -> ToolResult:
        planned = await plan(args, ctx)
        if isinstance(planned, str):
            return ToolResult(planned, is_error=True)
        task_id = await repo.add(
            ctx.user.id,
            REMIND,
            args.text,
            planned.rule.model_dump(mode="json"),
            planned.timezone,
            planned.at,
            clock(),
        )
        text = when(planned.rule, planned.at, planned.timezone)
        return ToolResult(f"已建立提醒 [#{task_id}]：{text}。時間到會私訊使用者。")

    return ToolSpec(
        name="schedule_task",
        group=GROUP,
        keywords=KEYWORDS,
        description="Set a reminder that the bot sends to the user by DM at a set time.",
        when_to_use=(
            "the user asks to be reminded of something later. The user confirms on a card before "
            "it is created, so do not ask for confirmation yourself."
        ),
        when_not_to_use=(
            "the user did not ask for a reminder, or the time is unclear: ask first. It only sends "
            "a fixed text: it cannot look things up, run tasks, or watch for changes."
        ),
        examples=(
            ToolExample(
                "「明天下午三點提醒我繳電話費」, and today is 2026-12-24",
                {"text": "繳電話費", "repeat": "once", "date": "2026-12-25", "time": "15:00"},
            ),
            ToolExample(
                "「半小時後叫我關火」", {"text": "關火", "repeat": "once", "after_minutes": 30}
            ),
            ToolExample(
                "「每週一和週四早上八點提醒我倒垃圾」",
                {"text": "倒垃圾", "repeat": "weekly", "time": "08:00", "weekdays": ["mon", "thu"]},
            ),
        ),
        args_model=ScheduleTaskArgs,
        func=schedule_task,
        confirm=confirm,
        risk=Risk.WRITE,
        flag=FLAG,
        timeout_s=5,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_schedule_task(deps.tasks, deps.access, deps.incognito, deps.profiles)
