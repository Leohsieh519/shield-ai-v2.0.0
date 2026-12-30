"""排隊中的狀態與換模型的選單（#617）。"""

from dataclasses import dataclass

import discord
from discord import ui

from shield_ai.adapters.discord.ui import ids
from shield_ai.agent.events import Queued

SWITCH = "switch"
MAX_OPTIONS = 25
SWITCH_ID = 106
"""選單的元件 id；固定的理由同 `task_controls` 的按鈕（#689）。"""


@dataclass(frozen=True, slots=True)
class Queueing:
    """正在排隊，而且可以改用別家的模型。"""

    event: Queued
    session_id: str
    owner_id: int


def switch_custom_id(session_id: str, owner_id: int) -> str:
    """參數放提問者的 user id，只有他能換。"""
    return ids.encode(SWITCH, session_id, str(owner_id))


def queue_status(position: int) -> str:
    ahead = f"前面還有 {position - 1} 個" if position > 1 else "下一個就是你"
    return f"⏳ 排隊中，{ahead}"


def switch_items(queue: Queueing) -> list[ui.Item[ui.LayoutView]]:
    select = ui.Select[ui.LayoutView](
        placeholder="換一家的模型，只換這一次",
        options=[
            discord.SelectOption(label=o.name[:100], value=o.key, description=o.detail)
            for o in queue.event.options[:MAX_OPTIONS]
        ],
        custom_id=switch_custom_id(queue.session_id, queue.owner_id),
        id=SWITCH_ID,
    )
    return [ui.TextDisplay(f"-# {queue.event.note}"), ui.ActionRow(select)]
