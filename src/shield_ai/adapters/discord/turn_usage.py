"""`/admin`「⚙️ 系統」頁的「查詢一次回答」（02 §5 的 Trace 檢視，#681）。

貼上回答卡的訊息連結，從按鈕的 `custom_id` 找到 `session_id`，再讀那次回答的 `usage_events`。
只有用量，沒有提問與回答的內容，所以不需要除錯模式。Modal 與權限檢查在 `admin.py`。
"""

import re
from collections.abc import Sequence
from datetime import timedelta

import discord

from shield_ai.adapters.discord.branch import FOLLOW, walk
from shield_ai.adapters.discord.interactions import STOP
from shield_ai.adapters.discord.ui import ids
from shield_ai.adapters.discord.ui.cards.approval import APPROVE
from shield_ai.adapters.discord.ui.cards.question import ASK
from shield_ai.adapters.discord.ui.cards.task_controls import TASK
from shield_ai.control.access import TAIPEI
from shield_ai.storage.usage import UsageRecord

LOOK_BACK = timedelta(days=1)
"""從卡片送出的前一天開始找：長答案的最後一則、停下來等人的任務，卡片比第一次呼叫模型晚。"""
MAX_LINES = 25
BAD_LINK = "⛔ 請貼上訊息連結（在訊息上按右鍵 → 複製訊息連結）。"
UNREADABLE = "讀不到這則訊息：可能已經刪除，或 bot 看不到那個頻道。"
NOT_A_CARD = "這則訊息沒有可以查詢的回答。長答案拆成多則時，請用**最後一則**（有按鈕的那一則）。"
NO_USAGE = "找不到這次回答的用量：可能還沒呼叫模型就結束了。"

_LINK = re.compile(
    r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/channels/(?:\d+|@me)/(\d{1,20})/(\d{1,20})"
)
_TURN_BUTTONS = {FOLLOW, STOP, TASK, APPROVE, ASK}
"""`custom_id` 裡放 `session_id` 的按鈕。"""
_PURPOSES = {"chat": "回答", "memory": "擷取記憶", "watch": "監看"}


def parse_link(text: str) -> tuple[int, int] | None:
    """訊息連結 → `(頻道, 訊息)`；不是訊息連結時是 `None`。"""
    match = _LINK.fullmatch(text.strip())
    return None if match is None else (int(match[1]), int(match[2]))


def session_of(message: discord.Message) -> str | None:
    """回答卡是哪一次回答；不是回答卡時是 `None`。

    別人的訊息也可以放同樣格式的按鈕，呼叫端要先確認作者。
    """
    for component in walk(message.components):
        parsed = ids.decode(getattr(component, "custom_id", None) or "")
        if parsed is not None and parsed.action in _TURN_BUTTONS:
            return parsed.session_id
    return None


def _line(record: UsageRecord) -> str:
    at = f"`{record.created_at.astimezone(TAIPEI):%H:%M:%S}`"
    points = f"，扣 {record.points / 10:g} 點" if record.points else ""
    if record.purpose == "tool":
        return f"- {at} 🔧 `{record.model}`{points}"
    purpose = _PURPOSES.get(record.purpose, record.purpose)
    return (
        f"- {at} 🤖 `{record.model[:60]}`（{purpose}）：輸入 {record.input_tokens:,}"
        f"（快取 {record.cached_tokens:,}）、輸出 {record.output_tokens:,}"
        f"，${record.cost_usd:.4f}{points}"
    )


def usage_text(records: Sequence[UsageRecord]) -> str:
    """一次回答的用量，舊的在前；`records` 不能是空的。"""
    first = records[0]
    tools = sum(r.purpose == "tool" for r in records)
    points = sum(r.points or 0 for r in records)
    lines = [
        "### 🧾 這次回答的用量",
        f"- 使用者：<@{first.user_id}>　日期：{first.created_at.astimezone(TAIPEI):%Y-%m-%d}",
        f"- 合計：呼叫模型 {len(records) - tools} 次、工具 {tools} 次"
        f"，輸入 {sum(r.input_tokens for r in records):,}"
        f"、輸出 {sum(r.output_tokens for r in records):,} token"
        f"，${sum(r.cost_usd for r in records):.4f}"
        + (f"，扣 {points / 10:g} 點" if points else ""),
        "",
        *map(_line, records[:MAX_LINES]),
    ]
    if len(records) > MAX_LINES:
        lines.append(f"- 還有 {len(records) - MAX_LINES} 筆沒有列出（合計有算進去）")
    lines.append(
        "-# 時間是台灣時間：模型是回答完的時間，工具是開始執行的時間。"
        "內容審查沒有記用量，不在裡面。"
    )
    return "\n".join(lines)
