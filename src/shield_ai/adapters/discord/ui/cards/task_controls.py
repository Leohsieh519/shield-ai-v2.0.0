"""任務卡的控制鈕（07 §4.1–4.2，#259）。

`custom_id` 是 `sa:1:task:{session_id}:{動作}`（#253）：沒有提問者 id，
handler 從 DB 讀 Session 判斷是不是本人。
"""

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids, theme

TASK = "task"
PROCEED = "proceed"
STOP = "stop"
PAUSE = "pause"
INSTRUCT = "instruct"
ACTIONS = (PROCEED, STOP, PAUSE, INSTRUCT)

PROCEED_ID, PAUSE_ID, STOP_ID, INSTRUCT_ID = 102, 103, 104, 105
"""按鈕的元件 id。執行中的卡片會自己更新，用 Discord 自動編的 id 會跟著元件數量移動，
按下後的載入動畫就跑到旁邊的按鈕上（#689）。比元件上限（40）大，不會和自動編的重複。
"""

PAUSED_NOTICE = "⏸ bot 重新啟動，已暫停。按「繼續」從中斷的地方接著做。"
USER_PAUSED = "⏸ 已暫停。按「繼續」接著做。"


def task_custom_id(session_id: str, action: str) -> str:
    return ids.encode(TASK, session_id, action)


def _button(
    label: str, emoji: str, custom_id: str, style: discord.ButtonStyle, component_id: int
) -> ui.Button[ui.LayoutView]:
    return ui.Button[ui.LayoutView](
        style=style, label=label, emoji=emoji, custom_id=custom_id, id=component_id
    )


def stop_button(custom_id: str) -> ui.Button[ui.LayoutView]:
    style = discord.ButtonStyle.secondary
    return _button(theme.STOP_LABEL, theme.STOP_EMOJI, custom_id, style, STOP_ID)


def running_controls(session_id: str, stop_id: str) -> ui.ActionRow[ui.LayoutView]:
    """執行中：⏸ 暫停、⏹ 停止、💬 補充指示。停止沿用回答卡的停止鈕（`stop_id`）。"""
    secondary = discord.ButtonStyle.secondary
    return ui.ActionRow(
        _button("暫停", "⏸", task_custom_id(session_id, PAUSE), secondary, PAUSE_ID),
        stop_button(stop_id),
        _button("補充指示", "💬", task_custom_id(session_id, INSTRUCT), secondary, INSTRUCT_ID),
    )


def paused_controls(session_id: str) -> ui.ActionRow[ui.LayoutView]:
    """已暫停：▶ 繼續、⏹ 停止。"""
    return ui.ActionRow(
        _button(
            "繼續",
            "▶",
            task_custom_id(session_id, PROCEED),
            discord.ButtonStyle.primary,
            PROCEED_ID,
        ),
        stop_button(task_custom_id(session_id, STOP)),
    )
