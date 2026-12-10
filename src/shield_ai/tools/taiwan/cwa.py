"""中央氣象署開放資料 API 的共用呼叫（`cwa_forecast`、`cwa_observation` 用）。

- 經過 netguard（擋內網、大小上限、逾時）。
- 金鑰照 CWA 的規定放在 `Authorization` 查詢參數；完整網址含金鑰，
  所以不寫進日誌、錯誤訊息或回傳內容。
- 同一份資料在記憶體快取一段時間（沿用 v1），不必每次呼叫都重抓全台資料。
"""

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
import structlog
from yarl import URL

from shield_ai.safety import netguard

log = structlog.get_logger(__name__)

CWA_BASE_URL = "https://opendata.cwa.gov.tw"
TAIWAN = timezone(timedelta(hours=8), "Asia/Taipei")
"""台灣沒有夏令時間，用固定位移，不需要 `zoneinfo`（Windows 要另外裝 tzdata）。"""
WEEKDAYS = ("一", "二", "三", "四", "五", "六", "日")


class CwaError(Exception):
    """訊息是給模型看的中文說明，不含網址與金鑰。"""


def parse_time(value: str) -> datetime:
    """CWA 的時間有 `2026-12-10 18:00:00`（沒有時區）和 ISO 8601 兩種，沒有時區的是台灣時間。"""
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=TAIWAN) if parsed.tzinfo is None else parsed.astimezone(TAIWAN)


class CwaClient:
    def __init__(self, web: aiohttp.ClientSession, api_key: str, *, base_url: str) -> None:
        self._web = web
        self._api_key = api_key
        self._base_url = base_url
        self._cache: dict[str, tuple[float, Any]] = {}

    async def get(
        self,
        path: str,
        params: dict[str, str],
        *,
        ttl_s: float,
        max_bytes: int = netguard.MAX_BYTES,
        timeout_s: float = netguard.TIMEOUT_S,
    ) -> Any:
        """GET 一個 CWA 資料集，回傳解析後的 JSON；失敗時丟 `CwaError`。"""
        cache_key = f"{path}?{sorted(params.items())}"
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached is not None and cached[0] > now:
            return cached[1]

        url = URL(self._base_url + path).with_query({**params, "Authorization": self._api_key})
        try:
            result = await netguard.fetch(
                self._web, str(url), max_bytes=max_bytes, timeout_s=timeout_s
            )
        except (netguard.NetguardError, aiohttp.ClientError) as exc:
            # 只記錯誤類型：aiohttp 的錯誤訊息可能帶著含金鑰的網址
            log.warning("cwa_failed", path=path, error=type(exc).__name__)
            raise CwaError("中央氣象署服務連線失敗，請稍後再試。") from None

        if result.status in (401, 403):
            # 金鑰設定錯誤：模型重試也沒用
            log.error("cwa_auth_failed", path=path, status=result.status)
            raise CwaError("中央氣象署服務目前無法使用（設定錯誤），請不要再呼叫天氣工具。")
        if result.status >= 400:
            log.warning("cwa_failed", path=path, status=result.status)
            raise CwaError(f"中央氣象署服務暫時無法使用（HTTP {result.status}），請稍後再試。")
        try:
            data = json.loads(result.body)
        except ValueError:
            log.warning("cwa_bad_json", path=path)
            raise CwaError("中央氣象署回傳的資料無法解析，請稍後再試。") from None

        self._cache[cache_key] = (now + ttl_s, data)
        return data
