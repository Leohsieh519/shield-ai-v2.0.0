"""核准區塊（docs/07-interaction-ui.md §7，#269）：`DANGEROUS` 工具執行前，請提問者本人決定。

接在回答卡下面（和提問區塊一樣）。按鈕 `sa:1:approve:{session_id}:{once|session|deny}`
（#253）：等待的是哪個工具呼叫、誰可以按，都從 DB 的等待狀態讀，bot 重啟後照樣能按。
"""

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.agent.events import ApprovalRequested
from shield_ai.agent.protocol import Decision

APPROVE = "approve"
DECISIONS: tuple[Decision, ...] = ("once", "session", "deny")
REASON_CHARS = 200


def approve_custom_id(session_id: str, decision: Decision) -> str:
    return ids.encode(APPROVE, session_id, decision)


def _one_line(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _code(text: str) -> str:
    """參數預覽放進程式碼區塊；內容裡的 ``` 會提早結束區塊，拆開它。"""
    return "```json\n" + text.replace("```", "`​``") + "\n```"


def _render_confirm(text: str, session_id: str) -> ui.Container[ui.LayoutView]:
    """要本人確認的工具（`ToolSpec.confirm`，#586）：說明是寫給人看的，已經過輸出審查。"""
    return ui.Container(
        ui.TextDisplay(text),
        ui.ActionRow[ui.LayoutView](
            ui.Button(
                style=discord.ButtonStyle.success,
                label="✅ 確認",
                custom_id=approve_custom_id(session_id, "once"),
            ),
            ui.Button(
                style=discord.ButtonStyle.secondary,
                label="✖ 取消",
                custom_id=approve_custom_id(session_id, "deny"),
            ),
        ),
        ui.TextDisplay("-# 只有提問的人可以按 ・ 30 分鐘內沒有確認就不執行"),
        accent_color=theme.APPROVAL_COLOR,
    )


def render_approval(event: ApprovalRequested, session_id: str) -> ui.Container[ui.LayoutView]:
    """工具名稱、參數預覽（Agent 已經遮罩、截斷）、風險與理由（已經過輸出審查）、三顆按鈕。"""
    if event.confirm is not None:
        return _render_confirm(event.confirm, session_id)
    note = f"-# 風險：{event.risk.value.upper()}"
    if event.reason:
        note += f" ・ 原因：{_one_line(event.reason, REASON_CHARS)}"
    buttons = ui.ActionRow[ui.LayoutView](
        ui.Button(
            style=discord.ButtonStyle.success,
            label="✅ 允許一次",
            custom_id=approve_custom_id(session_id, "once"),
        ),
        ui.Button(
            style=discord.ButtonStyle.secondary,
            label="✅ 本任務都允許",
            custom_id=approve_custom_id(session_id, "session"),
        ),
        ui.Button(
            style=discord.ButtonStyle.danger,
            label="✖ 拒絕",
            custom_id=approve_custom_id(session_id, "deny"),
        ),
    )
    return ui.Container(
        ui.TextDisplay(f"### 🛡️ 需要你的允許\nAgent 想要執行：**{event.tool}**"),
        ui.TextDisplay(_code(event.preview)),
        ui.TextDisplay(note),
        buttons,
        ui.TextDisplay("-# 由核准者決定（預設是提問的人）・ 30 分鐘內沒有決定就不執行"),
        accent_color=theme.APPROVAL_COLOR,
    )
