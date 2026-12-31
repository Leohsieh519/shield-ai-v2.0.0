"""`/admin` 的「💳 方案與額度」頁：配額與預算的部分（#132）。

這裡是不依賴 `discord` 的部分：有哪些配額 key、能設定哪些對象、數值驗證與頁面文字。
面板、Modal 與二次確認在 `admin.py`。寫入走 `TrialQuota.set`（和稽核同一個交易），
這個模組只讀。

- 預設值來自 `config/default.yaml`（`Home.quota_defaults`）；覆寫在 `quotas` 資料表：
  `global` 那一列改所有人的預設，`user` / `channel` / `guild` 那一列只改那一個對象。
- 次數類的上限 0 = 不限制；預算 0 = 停止服務（`control/quotas.py` 的 `NO_LIMIT`）；
  工具扣的點數 0 = 不扣，只有全域（#584）；監看的最短間隔沒有 0。
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from shield_ai.control.quotas import (
    DAILY_BUDGET,
    DAILY_RUNS,
    IMAGE_POINTS,
    MAX_REMINDERS,
    MAX_SCHEDULES,
    MONTHLY_BUDGET,
    NO_LIMIT,
    RATE_KEYS,
    SEARCH_POINTS,
    WATCH_MINUTES,
    Period,
    QuotaScope,
)
from shield_ai.scheduler.rule import MIN_EVERY

MAX_COUNT = 1_000_000
"""次數類上限的最大值。"""
MAX_WATCH = 60 * 24
"""監看的最短間隔最長設到幾分鐘（一天）。"""
MAX_POINTS = 100.0
"""工具每次扣的點數的最大值（和模型的倍率相同）。"""
MAX_BUDGET = 100_000.0
"""預算的最大值（USD）。"""
LIST_LIMIT = 12
"""個別對象的覆寫最多列幾筆，其餘寫「還有 N 筆」（Components V2 一則訊息 4000 字）。"""

SCOPE_LABELS: dict[QuotaScope, str] = {
    "global": "全域",
    "guild": "伺服器",
    "channel": "頻道",
    "user": "使用者",
}
_PERIOD: dict[Period, str] = {"daily": "今天", "monthly": "本月"}
_BUDGET_PERIOD: dict[str, Period] = {DAILY_BUDGET: "daily", MONTHLY_BUDGET: "monthly"}


@dataclass(frozen=True, slots=True)
class QuotaKey:
    key: str
    label: str
    kind: Literal["count", "budget", "points", "minutes"]
    scope: QuotaScope
    """全域以外，這個 key 還能針對哪一種對象覆寫（`control/quotas.py` 的讀法）。"""


QUOTA_KEYS = (
    QuotaKey(DAILY_BUDGET, "每日預算", "budget", "guild"),
    QuotaKey(MONTHLY_BUDGET, "每月預算", "budget", "guild"),
    QuotaKey(RATE_KEYS["user"], "使用者每分鐘請求數", "count", "user"),
    QuotaKey(RATE_KEYS["channel"], "頻道每分鐘請求數", "count", "channel"),
    QuotaKey(RATE_KEYS["guild"], "伺服器每分鐘請求數", "count", "guild"),
    QuotaKey(SEARCH_POINTS, "每次搜尋扣的點數", "points", "global"),
    QuotaKey(IMAGE_POINTS, "每次生圖扣的點數", "points", "global"),
    QuotaKey(MAX_REMINDERS, "每人最多幾個提醒", "count", "user"),
    QuotaKey(MAX_SCHEDULES, "每人最多幾個排程加監看", "count", "user"),
    QuotaKey(DAILY_RUNS, "每人每天自動執行幾次排程", "count", "user"),
    QuotaKey(WATCH_MINUTES, "監看最短幾分鐘一次", "minutes", "user"),
)
_BY_KEY = {k.key: k for k in QUOTA_KEYS}


def quota_items(scope: QuotaScope) -> list[QuotaKey]:
    """這種對象能設定哪幾項；全域每一項都能設。"""
    return [k for k in QUOTA_KEYS if scope in ("global", k.scope)]


def choice_label(scope: QuotaScope, item: QuotaKey) -> str:
    return f"{SCOPE_LABELS[scope]}：{item.label}"


_COUNT = re.compile(r"[0-9]+")
_POINTS = re.compile(r"[0-9]+(\.[0-9])?")
_MONEY = re.compile(r"[0-9]+(\.[0-9]{1,4})?")


def parse_quota_value(item: QuotaKey, text: str) -> float | None:
    """數值；空白 = `None`（刪除覆寫、改回預設）。不合法時拋出 `ValueError`。"""
    text = text.strip().removeprefix("$")
    if not text:
        return None
    if item.kind == "count":
        if not _COUNT.fullmatch(text) or int(text) > MAX_COUNT:
            raise ValueError(f"「{item.label}」要填 0 到 {MAX_COUNT} 的整數（0 = 不限制）")
        return float(int(text))
    if item.kind == "minutes":
        if not _COUNT.fullmatch(text) or not MIN_EVERY <= int(text) <= MAX_WATCH:
            raise ValueError(f"「{item.label}」要填 {MIN_EVERY} 到 {MAX_WATCH} 的整數")
        return float(int(text))
    if item.kind == "points":
        if not _POINTS.fullmatch(text) or float(text) > MAX_POINTS:
            raise ValueError(
                f"「{item.label}」要填 0 到 {MAX_POINTS:g} 的數字（最多 1 位小數，0 = 不扣點）"
            )
        return float(text)
    if not _MONEY.fullmatch(text) or float(text) > MAX_BUDGET:
        raise ValueError(
            f"「{item.label}」要填 0 到 {MAX_BUDGET:g} 的美元金額（最多 4 位小數，0 = 停止服務）"
        )
    return float(text)


def stops_service(item: QuotaKey, value: float | None) -> bool:
    """預算設成 0 = 停止服務，要二次確認（Leo 2026-12-12 決定）。"""
    return item.kind == "budget" and value == 0


def format_value(item: QuotaKey, value: float) -> str:
    if item.kind == "budget":
        return "$0（停止服務）" if value <= 0 else f"${value:g}"
    if item.kind == "points":
        return f"{value:g} 點" if value else "不扣點"
    if item.kind == "minutes":
        return f"{int(value)} 分鐘"
    return "不限制" if value == NO_LIMIT else f"{int(value)}"


@dataclass(frozen=True, slots=True)
class QuotaView:
    """頁面的資料：開頁、每次變更、按 🔄 時重新讀。"""

    overrides: Mapping[tuple[str, int, str], float] = field(default_factory=dict)
    """`QuotaRepo.overrides()`：`(scope, scope_id, key)` → 值。"""
    spend: Mapping[Period, tuple[float, float]] = field(default_factory=dict)
    """`TrialQuota.global_spend()`：今天、本月的 `(花費, 預算)`。"""


def _ref(scope: QuotaScope, target_id: int) -> str:
    mention = {"user": f"<@{target_id}> ", "channel": f"<#{target_id}> "}.get(scope, "")
    return f"{mention}`{target_id}`"


def _global_line(item: QuotaKey, view: QuotaView, defaults: Mapping[str, float]) -> str:
    default = defaults[item.key]
    override = view.overrides.get(("global", 0, item.key))
    value = default if override is None else override
    tag = " · 預設" if override is None else f" · 全域覆寫（預設 {format_value(item, default)}）"
    period = _BUDGET_PERIOD.get(item.key)
    if period is not None and period in view.spend:
        spent, budget = view.spend[period]
        share = f"（{spent / budget:.0%}）" if budget > 0 else ""
        return (
            f"- {item.label}：{_PERIOD[period]}已用 ${spent:.4f} / "
            f"**{format_value(item, budget)}**{share}{tag}"
        )
    return f"- {item.label}：**{format_value(item, value)}**{tag}"


def _override_line(scope: QuotaScope, target_id: int, item: QuotaKey, value: float) -> str:
    return (
        f"- {SCOPE_LABELS[scope]} {_ref(scope, target_id)} · {item.label}："
        f"{format_value(item, value)}"
    )


def target_quota_lines(
    scope: QuotaScope, target_id: int, view: QuotaView, defaults: Mapping[str, float]
) -> list[str]:
    """這個對象每一項的上限，和它是自己的設定還是沿用全域。"""
    lines = []
    for item in quota_items(scope):
        own = view.overrides.get((scope, target_id, item.key))
        if own is not None:
            lines.append(f"- {item.label}：**{format_value(item, own)}** · 自己的設定")
        elif item.kind == "budget":  # 伺服器預算沒有預設，全域預算是另外算的
            lines.append(f"- {item.label}：不限（沒有設定）")
        else:
            value = view.overrides.get(("global", 0, item.key), defaults[item.key])
            lines.append(f"- {item.label}：{format_value(item, value)} · 沿用全域")
    return lines


def quota_text(view: QuotaView, defaults: Mapping[str, float], note: str = "") -> str:
    lines = ["### 💰 配額與預算"]
    if note:
        lines.append(note)
    lines.append("**全域**（對所有人的預設；個別對象可以另外覆寫）")
    lines += [_global_line(item, view, defaults) for item in QUOTA_KEYS]
    order = {k.key: i for i, k in enumerate(QUOTA_KEYS)}
    scopes = list(SCOPE_LABELS)
    own = sorted(
        (
            (scope, scope_id, key, value)
            for (scope, scope_id, key), value in view.overrides.items()
            if scope != "global" and key in order
        ),
        key=lambda r: (scopes.index(r[0]), r[1], order[r[2]]),  # type: ignore[arg-type]
    )
    lines.append(f"**個別對象的覆寫**（{len(own)}）")
    if not own:
        lines.append("- 沒有")
    for scope, scope_id, key, value in own[:LIST_LIMIT]:
        lines.append(_override_line(scope, scope_id, _BY_KEY[key], value))  # type: ignore[arg-type]
    if len(own) > LIST_LIMIT:
        lines.append(f"-# 還有 {len(own) - LIST_LIMIT} 筆沒有列出")
    lines.append(
        "-# 次數類 0 = 不限制，預算 0 = 停止服務；扣點只有正式計費時有作用；"
        "覆寫優先於全域，全域優先於預設"
        "（`config/default.yaml`）。伺服器預算沒有預設（不限）。即時生效，每個變更都寫進稽核日誌。"
    )
    return "\n".join(lines)
