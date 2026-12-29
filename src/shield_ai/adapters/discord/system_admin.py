"""`/admin` 的「⚙️ 系統」頁的除錯模式與「🛡️ 審查」頁的 fail-open（#132、#464）。

這裡是不依賴 `discord` 的部分：時數驗證與頁面文字。面板、Modal 與二次確認在 `admin.py`。
寫入走 `ModerationFailOpen`、`DebugMode`（都和稽核同一個交易），這個模組只讀。

還沒做的項目（02 §3.0）：**重新載入 YAML**（目前沒有執行期可重新載入的 YAML：模型目錄在 DB，
Skills / Agents 的 YAML 是 P3）。查詢一次回答的用量在 `turn_usage.py`（#681）。
"""

import re
from collections.abc import Sequence
from datetime import datetime

from shield_ai.control.access import TAIPEI
from shield_ai.control.fail_open import MAX_HOURS, FailOpen
from shield_ai.storage.debug import DebugPage, DebugSession

REASON_CHARS = 200
SHOWN_REASON_CHARS = 120
DEBUG_LIST = 10
"""系統頁列出幾位開著除錯模式的使用者（也是選單的上限），其餘寫「還有 N 位」。"""
MESSAGE_CHARS = 500
"""除錯查看時，每則訊息最多顯示幾個字（跳脫圍欄之後算，一頁才不會超過 Discord 的字數上限）。"""


def parse_id(text: str) -> int | None:
    """Discord ID；也接受貼上的 `<@123>`、`<#123>`。不是 ID 時回傳 `None`。"""
    match = re.fullmatch(r"<[@#][!&]?(\d+)>|(\d+)", text.strip())
    value = int((match and (match[1] or match[2])) or 0)
    return value if 0 < value < 2**63 else None


def parse_hours(text: str) -> int:
    """fail-open 的時數：1 到 `MAX_HOURS` 的整數。不合法時拋出 `ValueError`。"""
    text = text.strip()
    if not text.isdecimal() or not 1 <= int(text) <= MAX_HOURS:
        raise ValueError(f"時數要填 1 到 {MAX_HOURS} 的整數")
    return int(text)


def until_text(until: datetime) -> str:
    """台灣時間 `月-日 時:分`；最長 24 小時，只寫時間會分不出是今天還是明天。"""
    return until.astimezone(TAIPEI).strftime("%m-%d %H:%M")


def fail_open_line(fail_open: FailOpen) -> str:
    """總覽與審查頁的警告。"""
    return f"⚠️ 審查 fail-open 中，到 {until_text(fail_open.until)}（台灣時間）"


def fail_open_text(fail_open: FailOpen | None, note: str = "") -> str:
    lines = ["### 審查 fail-open"]
    if note:
        lines.append(note)
    if fail_open is None:
        lines.append("- 目前：fail-closed（預設）：審查服務無法使用時，拒絕處理並告知使用者")
    else:
        reason = fail_open.reason
        if len(reason) > SHOWN_REASON_CHARS:
            reason = reason[: SHOWN_REASON_CHARS - 1] + "…"
        lines.append(f"- 目前：**{fail_open_line(fail_open)}**")
        lines.append(f"- 原因：{reason}")
    lines.append(
        f"- 開啟後，**所有審查模型都無法使用**時改成放行（輸入、回答、生圖提示詞、圖片），"
        f"最長 {MAX_HOURS} 小時，到期自動恢復；審查正常判定擋下的內容照擋。"
        "每次放行都記在日誌，開啟與提前恢復寫進稽核。"
    )
    return "\n".join(lines)


def system_text(debug: Sequence[DebugSession], note: str = "") -> str:
    lines = ["### 除錯模式"]
    if note:
        lines.append(note)
    for d in debug[:DEBUG_LIST]:
        reason = d.reason if len(d.reason) <= 60 else d.reason[:59] + "…"
        lines.append(f"- <@{d.user_id}>：到 {until_text(d.until)}（台灣時間）｜{reason}")
    if len(debug) > DEBUG_LIST:
        lines.append(f"- 還有 {len(debug) - DEBUG_LIST} 位沒有列出")
    if not debug:
        lines.append("- 目前沒有開啟")
    lines.append(
        f"-# 開啟後最長 {MAX_HOURS} 小時（預設 1 小時），Developer 能在時效內查看這位使用者"
        "最近的對話（只有使用者與 bot 的訊息）；每次查看都寫稽核，不通知對方，不寫進日誌。"
        "只看得到還在保留期限內的對話，已刪除與 `/無痕` 的本來就沒有。"
    )
    lines += [
        "### 查詢一次回答",
        "貼上回答卡的訊息連結，看那次用了哪些模型與工具、token、費用和點數。"
        "只有用量，沒有提問與回答的內容。",
        "-# 重新載入 YAML（P3）還沒做。",
    ]
    return "\n".join(lines)


def debug_text(user_id: int, shown: DebugPage) -> str:
    """除錯查看的內容：使用者的原文是不可信的外部內容，放進程式碼圍欄並跳脫圍欄。"""
    head = f"### 🔍 除錯：<@{user_id}>"
    if shown.conversation_id is None:
        return (
            f"{head}\n這位使用者沒有保留中的對話（已刪除、`/無痕`、不保存或超過保留期限）。\n"
            "-# 這次查看已寫進稽核日誌。"
        )
    lines = []
    for m in shown.messages:
        who = "使用者" if m.role == "user" else "bot"
        # 先跳脫圍欄再截斷，長度上限才算得準
        # 相鄰的反引號之間都塞零寬空白：不管幾個連在一起，都湊不成三個
        text = re.sub(r"(?<=`)(?=`)", "\u200b", m.content)
        if len(text) > MESSAGE_CHARS:
            text = text[: MESSAGE_CHARS - 1] + "…"
        lines.append(f"[{m.created_at.astimezone(TAIPEI):%m-%d %H:%M} {who}] {text}")
    body = "\n".join(lines)
    return (
        f"{head}｜對話 #{shown.conversation_id}｜第 {shown.page + 1} / {shown.pages} 頁"
        f"（第 1 頁是最新的）\n```\n{body}\n```\n"
        f"-# 使用者的內容（不可信），每次查看都寫稽核；除錯模式到 {until_text(shown.until)}"
        "（台灣時間）。"
    )
