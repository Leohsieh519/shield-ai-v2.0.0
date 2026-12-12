"""`/admin` 的「⚙️ 系統」頁（#132）：目前只有審查 fail-open 的部分。

這裡是不依賴 `discord` 的部分：時數驗證與頁面文字。面板、Modal 與二次確認在 `admin.py`。
寫入走 `ModerationFailOpen`（和稽核同一個交易），這個模組只讀。

還沒做的項目（02 §3.0）：**重新載入 YAML**（目前沒有執行期可重新載入的 YAML：模型目錄在 DB，
Skills / Agents 的 YAML 是 P3）、**除錯模式**（下一個 PR）、**Trace 查詢**（P4）。
"""

from datetime import datetime

from shield_ai.control.access import TAIPEI
from shield_ai.control.fail_open import MAX_HOURS, FailOpen

REASON_CHARS = 200
SHOWN_REASON_CHARS = 120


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
    """首頁與系統頁的警告。"""
    return f"⚠️ 審查 fail-open 中，到 {until_text(fail_open.until)}（台灣時間）"


def system_text(fail_open: FailOpen | None, note: str = "") -> str:
    lines = ["## ⚙️ 系統", "### 審查 fail-open"]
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
        "每次放行都記在日誌，開啟與提前恢復寫進稽核。只有 Owner 能操作。"
    )
    lines.append("-# 重新載入 YAML（P3）、除錯模式、Trace 查詢（P4）還沒做。")
    return "\n".join(lines)
