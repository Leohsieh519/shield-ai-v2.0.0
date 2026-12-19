"""Developer 手動查詢各廠商金鑰額度（#303）。只回傳驗證過的數字與固定標籤。"""

import asyncio
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import aiohttp

from shield_ai.safety import netguard

TAIPEI = timezone(timedelta(hours=8))


@dataclass(frozen=True, slots=True)
class Balance:
    remaining: Decimal | None
    unit: str
    limit: Decimal | None = None
    reset: str = ""
    used: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Lookup:
    path: str
    parse: Callable[[dict[str, Any]], list[Balance]]


def _amount(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, str, Decimal)):
        raise ValueError
    n = Decimal(value)
    if not n.is_finite() or abs(n.adjusted()) > 30 or len(n.as_tuple().digits) > 30:
        raise ValueError
    return n


def deepseek(body: dict[str, Any]) -> list[Balance]:
    balances = []
    for item in body["balance_infos"]:
        currency = item["currency"]
        if currency not in ("USD", "CNY"):
            raise ValueError
        balances.append(Balance(_amount(item["total_balance"]), currency))
    if not 1 <= len(balances) <= 2:
        raise ValueError
    return balances


def openrouter(body: dict[str, Any]) -> list[Balance]:
    data = body["data"]
    if data["limit"] is None:
        return [Balance(None, "USD", used=_amount(data["usage"]))]
    limit = _amount(data["limit"])
    reset = {"daily": "每日", "weekly": "每週", "monthly": "每月"}.get(data.get("limit_reset"), "")
    remaining = data.get("limit_remaining")
    if remaining is None:
        remaining = limit - _amount(data["usage"])
    return [Balance(_amount(remaining), "USD", limit, reset)]


def aither(body: dict[str, Any]) -> list[Balance]:
    """`GET /v1/usage`（2026-12-19 用真實回應核對）：只有每日點數，UTC 00:00 重置。

    `{"object": "usage", "day": ..., "credits_used": 0, "credits_limit": 800,
    "credits_remaining": 800, "resets_at": "2026-12-20T00:00:00.000Z"}`；`name` 是帳號名稱，不讀。
    """
    if body["object"] != "usage":
        raise ValueError
    resets = datetime.fromisoformat(body["resets_at"]).astimezone(TAIPEI)
    return [
        Balance(
            _amount(body["credits_remaining"]),
            "點數",
            _amount(body["credits_limit"]),
            f"每日，下次 {resets:%m/%d %H:%M} ",
            _amount(body["credits_used"]),
        )
    ]


async def query(
    lookup: Lookup, base_url: str, keys: Sequence[str]
) -> list[tuple[str, list[Balance] | str]]:
    """只由內建 Vendor 指定目的地。禁止重導，單把金鑰失敗不影響其他把。"""
    slots = asyncio.Semaphore(4)

    async def one(key: str) -> list[Balance] | str:
        async with slots:
            try:
                async with session.get(
                    base_url + lookup.path,
                    headers={"Authorization": f"Bearer {key}"},
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status != 200:
                        return f"HTTP {response.status}"
                    raw = bytearray()
                    async for chunk in response.content.iter_chunked(8192):
                        raw.extend(chunk)
                        if len(raw) > 65536:
                            return "回應過大"
                    return lookup.parse(json.loads(raw, parse_float=Decimal))
            except TimeoutError:
                return "逾時"
            except (aiohttp.ClientError, netguard.NetguardError, OSError):
                return "連線失敗"
            except (
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                InvalidOperation,
                RecursionError,
            ):
                return "回應格式錯誤"

    async with netguard.create_session() as session:
        results = await asyncio.gather(*(one(key) for key in keys))
    return [
        (key[-4:] if len(key) > 4 else "****", result)
        for key, result in zip(keys, results, strict=True)
    ]
