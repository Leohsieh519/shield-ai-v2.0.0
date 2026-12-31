"""任務的時間規則與下一次時間（#586）。模型只填日期、時間、星期幾，下一次一律由程式算。"""

import datetime as dt
from typing import Annotated, Self
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

TAIPEI = "Asia/Taipei"
MIN_EVERY = 10
"""監看的最短間隔最低能設到幾分鐘；實際的最短間隔是配額 `WATCH_MINUTES`（F15）。"""
_TAIWAN = dt.timezone(dt.timedelta(hours=8), TAIPEI)


def zone(name: str) -> dt.tzinfo:
    """台灣沒有夏令時間，用固定位移：Windows 沒裝 tzdata 時也能算（同 `current_time`）。"""
    return _TAIWAN if name == TAIPEI else ZoneInfo(name)


class Rule(BaseModel):
    """有 `date` 是一次性的；沒有就是每天，或 `weekdays` 列出的那幾天。

    監看用 `every`：每隔幾分鐘一次，沒有 `time`。
    """

    model_config = ConfigDict(frozen=True)

    date: dt.date | None = None
    time: dt.time | None = None
    weekdays: tuple[Annotated[int, Field(ge=0, le=6)], ...] = ()
    """0 是星期一；空的是每天。"""
    every: Annotated[int, Field(ge=MIN_EVERY)] | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        if (self.time is None) == (self.every is None):
            raise ValueError("時間和間隔要剛好填一個")
        if self.every is not None and (self.date is not None or self.weekdays):
            raise ValueError("指定間隔時不能再指定日期或星期幾")
        if self.date is not None and self.weekdays:
            raise ValueError("指定日期時不能再指定星期幾")
        return self

    def next_after(self, now: dt.datetime, tz: dt.tzinfo) -> dt.datetime | None:
        """`now` 之後的下一次（UTC）；一次性的已經過了是 None。"""
        if self.every is not None:
            return now + dt.timedelta(minutes=self.every)
        assert self.time is not None  # `_one_kind` 檢查過
        if self.date is not None:
            days = [self.date]
        else:
            today = now.astimezone(tz).date()
            # 今天的時間已經過了時，每週一次的要看到下週同一天
            days = [today + dt.timedelta(days=n) for n in range(8)]
        for day in days:
            if self.weekdays and day.weekday() not in self.weekdays:
                continue
            at = dt.datetime.combine(day, self.time, tzinfo=tz).astimezone(dt.UTC)
            if at > now:
                return at
        return None
