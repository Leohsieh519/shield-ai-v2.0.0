"""`schedule_task` / `list_tasks` / `cancel_task` 共用的規則與文字（01 §5.10、#586）。

- 一律用 `ctx.user` 的任務：只看得到、刪得掉本人的。
- 在和 bot 的一對一私訊以外，不把任務內容交給模型：回答會公開在頻道裡（10 §6.1）。
"""

from datetime import datetime

from shield_ai.scheduler import REMIND, RUN, WATCH, Rule, zone
from shield_ai.scheduler.booking import NAMES
from shield_ai.scheduler.rule import TAIPEI
from shield_ai.scheduler.source import Source
from shield_ai.storage.scheduled_tasks import PAUSED, TaskInfo

GROUP = "tasks"
KEYWORDS = (
    "提醒", "排程", "定時", "鬧鐘", "取消提醒", "我的提醒", "監看", "通知我",
    "reminder", "schedule", "watch",
)  # fmt: skip
MAX_TEXT = 500
ICONS = {REMIND: "⏰", RUN: "🗓", WATCH: "👀"}

_WEEKDAYS = "一二三四五六日"


def when(rule: Rule, at: datetime, timezone: str) -> str:
    """給人看的時間，例如「每週一、三 08:00」；`at` 是下一次。"""
    note = "" if timezone == TAIPEI else f"（{timezone} 時間）"
    if rule.every is not None:
        hours, minutes = divmod(rule.every, 60)
        return f"每 {f'{hours} 小時' if not minutes else f'{rule.every} 分鐘'}檢查一次"
    assert rule.time is not None  # `Rule` 檢查過：時間和間隔剛好一個
    if rule.date is not None:
        local = at.astimezone(zone(timezone))
        return f"{local:%Y-%m-%d}（星期{_WEEKDAYS[local.weekday()]}）{local:%H:%M}，只有一次{note}"
    if rule.weekdays:
        days = "、".join(_WEEKDAYS[d] for d in sorted(set(rule.weekdays)))
        return f"每週{days} {rule.time:%H:%M}{note}"
    return f"每天 {rule.time:%H:%M}{note}"


def line(task: TaskInfo, *, private: bool) -> str:
    """清單的一行；`private` 是 False 時不寫內容。"""
    parts = [f"[#{task.id}] {ICONS[task.kind]} {NAMES[task.kind]}"]
    if private:
        parts.append(task.prompt)
        if task.source is not None:
            parts.append(Source.model_validate(task.source).label)
    if task.next_run_at is not None:
        parts.append(when(Rule.model_validate(task.rule), task.next_run_at, task.timezone))
    if task.status == PAUSED:
        parts.append(f"已暫停：{task.pause_reason}")
    return "｜".join(parts)
