"""`schedule_task`：建立提醒或排程（#586）。共用的規則見 `tasks.py`。

建立前一定要本人確認（`ToolSpec.confirm`，F15）：避免模型聽錯時間，也避免網頁或檔案裡的文字
替使用者建立長期任務。確認卡和真的建立時各算一次時間。
"""

import datetime as dt
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Self

from pydantic import BaseModel, Field, model_validator

from shield_ai.scheduler import FLAG, REMIND, RUN, Booking, Rule, zone
from shield_ai.scheduler.booking import NAMES, PAST, renews
from shield_ai.scheduler.rule import TAIPEI
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.builtin.tasks import GROUP, ICONS, KEYWORDS, MAX_TEXT, when

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAX_MINUTES = 60 * 24 * 7

RENEWAL = "\n-# 每 30 天要按一次續期，沒按會暫停。"
KEPT = {
    REMIND: "-# 時間到會私訊你。內容會保存到送出或你取消為止。",
    RUN: "-# 時間到會自動執行，結果私訊給你。執行時只查資料和產生檔案，不能問你問題，"
    "扣點和一般提問相同。內容會保存到做完或你取消為止。",
}


class ScheduleTaskArgs(BaseModel):
    kind: Literal["remind", "run"] = Field(
        description="remind: send `text` as is. run: you carry out `text` at that time and send "
        "the result (needs looking up or writing something new each time)"
    )
    text: str = Field(
        min_length=1,
        max_length=MAX_TEXT,
        description="In the user's language, without the time. remind: what to remind them about. "
        "run: the full instruction, understandable without this conversation (include the city, "
        "topic, language or format they asked for)",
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


def make_schedule_task(booking: Booking) -> ToolSpec:
    async def plan(args: ScheduleTaskArgs, ctx: ToolContext) -> _Plan | str:
        """算出時間；不能建立時回傳原因。"""
        if reason := await booking.refusal(ctx.user.id, args.kind):
            return reason
        timezone = (await booking.profile(ctx.user.id)).timezone or TAIPEI
        tz = zone(timezone)
        now = booking.clock()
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
        renewal = RENEWAL if renews(args.kind, planned.rule) else ""
        return ToolResult(
            f"### {ICONS[args.kind]} 建立這個{NAMES[args.kind]}嗎？\n{quoted}\n**時間**：{time}\n"
            f"{KEPT[args.kind]}{renewal}"
        )

    async def schedule_task(args: ScheduleTaskArgs, ctx: ToolContext) -> ToolResult:
        planned = await plan(args, ctx)
        if isinstance(planned, str):
            return ToolResult(planned, is_error=True)
        booked = await booking.create(ctx.user.id, args.kind, args.text, planned.rule)
        if isinstance(booked, str):
            return ToolResult(booked, is_error=True)
        text = when(planned.rule, booked.at, planned.timezone)
        return ToolResult(f"已建立{NAMES[args.kind]} [#{booked.id}]：{text}。時間到會私訊使用者。")

    return ToolSpec(
        name="schedule_task",
        group=GROUP,
        keywords=KEYWORDS,
        description="Set a reminder, or a task you carry out at a set time; the user gets a DM.",
        when_to_use=(
            "the user asks to be reminded of something later, or wants something done at a later "
            "time or regularly (e.g. a daily news brief). The user confirms on a card before "
            "it is created, so do not ask for confirmation yourself."
        ),
        when_not_to_use=(
            "the user did not ask for it, or the time is unclear: ask first. It cannot watch for "
            "changes ('tell me when...'), and a run cannot ask questions, save memories, make "
            "images or post anywhere else."
        ),
        examples=(
            ToolExample(
                "「明天下午三點提醒我繳電話費」, and today is 2026-12-24",
                {
                    "kind": "remind",
                    "text": "繳電話費",
                    "repeat": "once",
                    "date": "2026-12-25",
                    "time": "15:00",
                },
            ),
            ToolExample(
                "「半小時後叫我關火」",
                {"kind": "remind", "text": "關火", "repeat": "once", "after_minutes": 30},
            ),
            ToolExample(
                "「每週一和週四早上八點提醒我倒垃圾」",
                {
                    "kind": "remind",
                    "text": "倒垃圾",
                    "repeat": "weekly",
                    "time": "08:00",
                    "weekdays": ["mon", "thu"],
                },
            ),
            ToolExample(
                "「每天早上七點給我台中天氣跟三則科技新聞」",
                {
                    "kind": "run",
                    "text": "整理台中今天的天氣和三則最新科技新聞，附上來源",
                    "repeat": "daily",
                    "time": "07:00",
                },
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
    return make_schedule_task(deps.booking)
