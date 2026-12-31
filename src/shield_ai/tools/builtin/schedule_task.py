"""`schedule_task`：建立提醒、排程或監看（#586）。共用的規則見 `tasks.py`。

建立前一定要本人確認（`ToolSpec.confirm`，F15）：避免模型聽錯時間，也避免網頁或檔案裡的文字
替使用者建立長期任務。確認卡和真的建立時各算一次時間；監看在這兩個時候各讀一次來源，
讀不到的不出確認卡。
"""

import datetime as dt
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Self

from pydantic import BaseModel, Field, model_validator

from shield_ai.scheduler import FLAG, REMIND, RUN, WATCH, Booking, Rule, zone
from shield_ai.scheduler.booking import NAMES, PAST, renews
from shield_ai.scheduler.rule import TAIPEI
from shield_ai.scheduler.source import ALERTS, PAGE, Source, SourceError
from shield_ai.scheduler.watch import Read
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.builtin.tasks import GROUP, ICONS, KEYWORDS, MAX_TEXT, when
from shield_ai.tools.taiwan.places import match_counties, split_county

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAX_MINUTES = 60 * 24 * 7

RENEWAL = "\n-# 每 30 天要按一次續期，沒按會暫停。"
KEPT = {
    REMIND: "-# 時間到會私訊你。內容會保存到送出或你取消為止。",
    RUN: "-# 時間到會自動執行，結果私訊給你。執行時只查資料和產生檔案，不能問你問題，"
    "扣點和一般提問相同。內容會保存到做完或你取消為止。",
    WATCH: "-# 從現在的內容開始比對，有符合的變化才私訊你，不扣點。網頁只看前 8,000 字。\n"
    "-# 變化要等下一次檢查才會發現，**不能當成即時的災害警報**。內容會保存到你取消為止。",
}


class ScheduleTaskArgs(BaseModel):
    kind: Literal["remind", "run", "watch"] = Field(
        description="remind: send `text` as is. run: you carry out `text` at that time and send "
        "the result (needs looking up or writing something new each time). watch: check `source` "
        "regularly and message them only when it changes in the way `text` describes"
    )
    text: str = Field(
        min_length=1,
        max_length=MAX_TEXT,
        description="In the user's language, without the time. remind: what to remind them about. "
        "run: the full instruction, understandable without this conversation (include the city, "
        "topic, language or format they asked for). watch: which change they want to know about",
    )
    repeat: Literal["once", "daily", "weekly", "interval"] = Field(
        description="interval: only for watch, and the only choice for it"
    )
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
    every_minutes: int | None = Field(
        default=None,
        ge=1,
        le=MAX_MINUTES,
        description="Only for watch: minutes between checks, exactly as the user asked. If that is "
        "too short, the card tells them and uses the shortest allowed. If the user did not say: "
        "30 for alerts, 60 for the others",
    )
    source: Literal["alerts", "forecast", "page"] | None = Field(
        default=None,
        description="Only for watch. alerts: weather warnings in Taiwan; forecast: weather "
        "forecast of a county or city in Taiwan; page: one web page",
    )
    target: str = Field(
        default="",
        max_length=500,
        description="Only for watch. page: the full URL the user gave. alerts, forecast: county or "
        "city in Chinese (alerts: empty = all of Taiwan)",
    )

    @model_validator(mode="after")
    def _complete(self) -> Self:
        watching = self.kind == WATCH
        if any(
            filled != watching
            for filled in (
                self.repeat == "interval",
                self.every_minutes is not None,
                self.source is not None,
            )
        ):
            raise ValueError("kind=watch 要填 repeat=interval、every_minutes、source，其他不能填")
        if watching:
            if self.after_minutes or self.date or self.time or self.weekdays:
                raise ValueError("kind=watch 不能填日期或時間")
            self._check_target()
            return self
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

    def _check_target(self) -> None:
        if self.source == PAGE:
            if not re.fullmatch(r"https?://[^\s<>]+", self.target):
                raise ValueError("source=page 的 target 要填完整網址（http 或 https）")
        elif not self.target and self.source == ALERTS:
            return  # 全台灣
        elif not (match_counties(self.target) or split_county(self.target)[0]):
            raise ValueError("target 要填台灣的縣市，例如「臺中市」")


@dataclass(frozen=True, slots=True)
class _Plan:
    rule: Rule
    timezone: str
    at: dt.datetime


def raised(args: ScheduleTaskArgs, rule: Rule) -> str:
    """要求的間隔太短、調成最短間隔時的說明；沒有調整是空字串。"""
    if rule.every == args.every_minutes:
        return ""
    return f"監看目前最短每 {rule.every} 分鐘一次，不能設成 {args.every_minutes} 分鐘。"


def make_schedule_task(booking: Booking, read: Read) -> ToolSpec:
    async def current(args: ScheduleTaskArgs, ctx: ToolContext) -> tuple[Source, str] | None:
        """監看的來源與目前的內容；不是監看時是 None，讀不到時丟 `SourceError`。"""
        if args.source is None:
            return None
        source = Source(kind=args.source, target=args.target)
        return source, await read(ctx.user.id, source)

    async def plan(args: ScheduleTaskArgs, ctx: ToolContext) -> _Plan | str:
        """算出時間；不能建立時回傳原因。"""
        if reason := await booking.refusal(ctx.user.id, args.kind):
            return reason
        timezone = (await booking.profile(ctx.user.id)).timezone or TAIPEI
        tz = zone(timezone)
        now = booking.clock()
        if args.every_minutes is not None:
            rule = Rule(every=max(args.every_minutes, await booking.shortest(ctx.user.id)))
        elif args.after_minutes is not None:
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
        try:
            watched = await current(args, ctx)
        except SourceError as exc:
            return ToolResult(str(exc), is_error=True)
        where = f"**來源**：{watched[0].label}\n" if watched else ""
        quoted = "\n".join(f"> {row}" for row in args.text.splitlines())
        stamp = int(planned.at.timestamp())
        if args.after_minutes is not None:
            time = f"按下確認後 {args.after_minutes} 分鐘，只有一次"
        else:
            time = f"{when(planned.rule, planned.at, planned.timezone)}\n**下一次**：<t:{stamp}:R>"
            if note := raised(args, planned.rule):
                time = f"{time}\n⚠️ {note}"
        renewal = RENEWAL if renews(args.kind, planned.rule) else ""
        return ToolResult(
            f"### {ICONS[args.kind]} 建立這個{NAMES[args.kind]}嗎？\n{quoted}\n"
            f"{where}**時間**：{time}\n"
            f"{KEPT[args.kind]}{renewal}"
        )

    async def schedule_task(args: ScheduleTaskArgs, ctx: ToolContext) -> ToolResult:
        planned = await plan(args, ctx)
        if isinstance(planned, str):
            return ToolResult(planned, is_error=True)
        try:
            source, seen = await current(args, ctx) or (None, None)
        except SourceError as exc:
            return ToolResult(str(exc), is_error=True)
        booked = await booking.create(
            ctx.user.id, args.kind, args.text, planned.rule, source=source, seen=seen
        )
        if isinstance(booked, str):
            return ToolResult(booked, is_error=True)
        text = when(planned.rule, booked.at, planned.timezone)
        then = "有符合的變化" if source else "時間到"
        return ToolResult(
            f"已建立{NAMES[args.kind]} [#{booked.id}]：{text}。{then}會私訊使用者。"
            f"{raised(args, planned.rule)}"
        )

    return ToolSpec(
        name="schedule_task",
        group=GROUP,
        keywords=KEYWORDS,
        description=(
            "Set a reminder, a task you carry out at a set time, or a watch for changes; the user "
            "gets a DM."
        ),
        when_to_use=(
            "the user asks to be reminded of something later, or wants something done at a later "
            "time or regularly (e.g. a daily news brief), or wants to be told when a weather "
            "warning, a forecast or a web page changes. The user confirms on a card before "
            "it is created, so do not ask for confirmation yourself."
        ),
        when_not_to_use=(
            "the user did not ask for it, or the time or the page to watch is unclear: ask first. "
            "It cannot watch anything else (news, prices without a page, messages), and a run "
            "cannot ask questions, save memories, make images or post anywhere else."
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
            ToolExample(
                "「台中有大雨特報就通知我」",
                {
                    "kind": "watch",
                    "text": "發布大雨、豪雨特報，或等級改變",
                    "repeat": "interval",
                    "every_minutes": 30,
                    "source": "alerts",
                    "target": "臺中市",
                },
            ),
        ),
        args_model=ScheduleTaskArgs,
        func=schedule_task,
        confirm=confirm,
        risk=Risk.WRITE,
        flag=FLAG,
        timeout_s=35,  # 監看要先讀一次來源，最慢的（`ncdr_alerts`）是 30 秒
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_schedule_task(deps.booking, deps.read_source)
