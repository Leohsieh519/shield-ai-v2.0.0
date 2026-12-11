"""第一次使用的引導區塊（docs/11-user-flows.md §3.1，#134）。

第一次使用時**先正常回答**，再在回答卡最下面附上這個區塊（只出現一次）。
「⚙️ 快速設定」只問稱呼、城市、回答長度（10 §3，#135）。
"""

import discord
from discord import ui

from shield_ai.adapters.discord.help import MEMORY_PAGE
from shield_ai.adapters.discord.help import open_custom_id as help_custom_id
from shield_ai.adapters.discord.settings import SETUP_EMOJI, SETUP_LABEL, setup_custom_id
from shield_ai.adapters.discord.ui import ids, theme

WELCOME_ID = 101
"""引導區塊 `Container` 的元件 id：按「👌 知道了」時靠它從卡片上拿掉。

比一則訊息的元件上限（40）大，不會和 Discord 自動編的 id 重複。
"""
DISMISS = "welcome"

WELCOME_TEXT = (
    "👋 第一次見面！我會記住對你有用的事，讓之後的回答更貼近你；\n"
    "敏感資訊不會自動記，在公開頻道也不會提到你的私事。\n"
    "-# 想知道怎麼用，隨時下 `/說明`。"
)
MEMORY_LABEL = "記憶說明"
MEMORY_EMOJI = "🧠"
DISMISS_LABEL = "知道了"
DISMISS_EMOJI = "👌"


def dismiss_custom_id(owner_id: int) -> str:
    return ids.encode(DISMISS, str(owner_id))


def render_welcome(owner_id: int) -> ui.Container[ui.LayoutView]:
    setup = ui.Button[ui.LayoutView](
        style=discord.ButtonStyle.primary,
        label=SETUP_LABEL,
        emoji=SETUP_EMOJI,
        custom_id=setup_custom_id(),
    )
    memory = ui.Button[ui.LayoutView](
        style=discord.ButtonStyle.secondary,
        label=MEMORY_LABEL,
        emoji=MEMORY_EMOJI,
        custom_id=help_custom_id(MEMORY_PAGE),
    )
    dismiss = ui.Button[ui.LayoutView](
        style=discord.ButtonStyle.secondary,
        label=DISMISS_LABEL,
        emoji=DISMISS_EMOJI,
        custom_id=dismiss_custom_id(owner_id),
    )
    return ui.Container(
        ui.TextDisplay(WELCOME_TEXT),
        ui.ActionRow(setup, memory, dismiss),
        accent_color=theme.SLATE_BLUE,
        id=WELCOME_ID,
    )
