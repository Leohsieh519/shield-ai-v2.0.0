"""監看的來源（F15：只有警特報、天氣預報、指定網頁，#586）。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ALERTS, FORECAST, PAGE = "alerts", "forecast", "page"


class SourceError(Exception):
    """讀不到來源；訊息可以給使用者看。"""


class Source(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["alerts", "forecast", "page"]
    target: str = Field(max_length=500)
    """縣市（空字串是全台灣），或網址。會寫在通知裡，太長會超過 Discord 的字數上限。"""

    @property
    def label(self) -> str:
        """給人看的名稱。"""
        if self.kind == PAGE:
            return self.target
        return f"{self.target or '全台灣'}的{'天氣警特報' if self.kind == ALERTS else '天氣預報'}"
