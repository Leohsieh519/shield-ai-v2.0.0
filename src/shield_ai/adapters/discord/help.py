"""`/說明` 互動式說明（docs/11-user-flows.md §1、§1.6，#134）。

- `/說明`：ephemeral 多頁面板（#118 的 `ui/panel.py` 框架），用頁面選單切換。
- `&說明`：前綴指令不能回 ephemeral，先在頻道回一張「開始使用」的卡片，
  附「📖 完整說明」按鈕，按的人自己開面板（07 §10）。說明不是私密內容，所以卡片直接公開。
- 只列出**目前已經能用**的指令與功能；之後的 Issue 加上新指令時要一起更新這裡。
- 顯示這裡可用的前綴（11 §1.1）：伺服器有自訂前綴（#133）時顯示自訂的。
"""

import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import discord
import structlog
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.inbound import PrefixLookup, user_ref
from shield_ai.adapters.discord.ui import ids, panel, theme
from shield_ai.control.billing import Billing

log = structlog.get_logger(__name__)

PANEL = "help"
OPEN = "help"
"""`&說明` 卡片上「📖 完整說明」按鈕的動作名稱（`sa:1:help:help:`）。"""
OPEN_LABEL = "完整說明"
OPEN_EMOJI = "📖"

HelpOpener = Callable[[discord.Interaction, str], Awaitable[None]]
"""`(interaction, 頁面)` → 開啟按的人自己的說明面板，停在那一頁（不存在的頁停在第一頁）。"""
Banners = Callable[[discord.Interaction], Awaitable[Sequence[str]]]
"""這位使用者正在參加的試用活動的公告（#318）。"""
START = "start"
MEMORY_PAGE = "memory"


def _prefix_line(prefixes: Sequence[str]) -> str:
    shown = "、".join(f"`{p}`" for p in prefixes)
    return f"目前的前綴：{shown}（全形 `＆` 也可以，不分大小寫）"


def start_text(prefixes: Sequence[str]) -> str:
    """「開始使用」頁；`&說明` 的卡片也用這段。"""
    # 字母或數字結尾的前綴（例如 metaai）後面要接空格（11 §1.1）
    first = f"{prefixes[0]} " if prefixes[0][-1].isalnum() else prefixes[0]
    return "\n".join(
        [
            "## 📖 開始使用",
            "我是輝盾 AI，可以回答問題、查資料、讀你附上的檔案。",
            "",
            "**怎麼問**",
            f"・`/問 內容`，或在訊息開頭加前綴：`{first}問 內容`",
            f"・前綴後面直接接內容也可以：`{first}明天台中會下雨嗎`",
            "・私訊我時直接說話就好，不用前綴",
            "",
            _prefix_line(prefixes),
        ]
    )


COMMANDS_TEXT = "\n".join(
    [
        "## 🧾 指令",
        "每個指令都有 `/` 和前綴兩種寫法，功能相同（下面用 `&` 舉例）。",
        "",
        "・`/問`、`&問`（別名 `&ask`、`&q`）：提問與交辦。`/問` 可以附一個檔案",
        "・`/新對話`、`&新對話`（`&newchat`）：清空這裡的對話，從頭開始",
        "・`/無痕`、`&無痕`：開關無痕模式，不讀也不寫記憶",
        "・`/記憶`、`&記憶`：查看、刪除我記得的關於你的事",
        "・`/任務`、`&任務`：查看、停止你進行中的任務，可以跳到任務卡",
        "・`/技能 列表`、`&技能`：列出輝盾會的技能（翻譯、天氣簡報、寫程式、深入研究…）",
        "・`/技能 執行`、`&技能 執行 <名稱> <內容>`：指定用某個技能處理",
        "・`/技能 建立`、`/技能 編輯`：把常用的步驟存成自己的技能（只有你能用）",
        "・`/技能 分享`：把自己的技能送給輝盾的開發者審核，核准後這個伺服器的人都能用",
        "・`/設定`、`&設定`：稱呼、城市、回答的風格與長度、自訂提示詞；"
        "「模型與助理」可以選英文老師、程式助教等助理，或建立自己的",
        "・`/問` 的「助理」、`&問 -a 名稱 內容`：只有這一次用指定的助理",
        "・`/模型`：選擇模型、查看今日用量",
        "・`/說明`、`&說明`：開啟這份說明",
        "・`/伺服器設定`：伺服器管理員自訂前綴、開放 @ 回覆的頻道、下架分享的技能、"
        "寫伺服器資料與人設（需要「管理伺服器」權限）",
        "",
        "-# 前綴指令只認中文名稱和 `ask`、`q`、`newchat`；"
        "其他詞都當成問題，例如 `&help 我寫信` 會直接回答。",
    ]
)

CONVERSATION_TEXT = "\n".join(
    [
        "## 💬 對話",
        "・同一個頻道裡，每個人的對話各自分開；再問一次就是接著上一題",
        "・用助理回答時，每個助理也各有自己的對話",
        "・閒置 12 小時，或用 `/新對話`，就從頭開始",
        "・回答卡下面的「💬 接著問」：任何人都可以從那張卡接著問",
        "・直接**回覆**一張回答卡（自己或別人的，不用前綴），會從那張卡接著聊；"
        "回覆別人的卡只會帶入卡上公開的問答",
        "・回答中可以按「⏹ 停止」中斷",
    ]
)

ATTACHMENTS_TEXT = "\n".join(
    [
        "## 📎 附件與連結",
        "・`/問` 的附件參數，或在前綴指令的訊息裡直接上傳檔案",
        "・訊息裡的網址會一起讀取；Google 雲端檔案要設成「知道連結的任何人都能檢視」",
        "・每次最多 5 個（連結也算），單檔 8 MB、圖片 5 MB",
        "・目前讀得到：圖片（PNG、JPG、WebP、GIF）、PDF、Word / Excel / PowerPoint、"
        "純文字、Markdown、程式碼、JSON、CSV、網頁、Google 文件 / 試算表 / 簡報",
        "・讀不到的會列在回答卡最下面，並說明原因",
        "",
        "-# 讀到的文字會跟著對話保存，之後的問題可以接著問，最多 30 天"
        "（`/設定` 可以改短、`/無痕` 時不存）；原始檔案和圖片不保存。",
    ]
)

MEMORY_TEXT = "\n".join(
    [
        "## 🧠 記憶與隱私",
        "・聊天中對你以後有用的事（稱呼、所在地、偏好）會自動記住，"
        "回答卡會顯示「🧠 我記住了」，可以按「不要記」",
        "・也可以直接對我說「記住…」",
        "・敏感的事只在私訊使用，不會在公開頻道提到",
        "・`/記憶`：查看、刪除記憶；`/無痕`：暫時不讀也不寫記憶",
    ]
)


def _text(content: str) -> Callable[[panel.PanelView], Sequence[ui.Item[Any]]]:
    def render(view: panel.PanelView) -> Sequence[ui.Item[Any]]:
        return (ui.TextDisplay(content),)

    return render


def _everyone(role: panel.Role) -> bool:
    return True


def help_panel(
    prefixes: Sequence[str], banners: Sequence[str] = ()
) -> panel.Panel[panel.PanelView]:
    pages = (
        (START, "開始使用", "📖", "\n".join([start_text(prefixes), *banners])),
        ("commands", "指令", "🧾", COMMANDS_TEXT),
        ("conversation", "對話", "💬", CONVERSATION_TEXT),
        ("attachments", "附件與連結", "📎", ATTACHMENTS_TEXT),
        (MEMORY_PAGE, "記憶與隱私", "🧠", MEMORY_TEXT),
    )
    return panel.Panel(
        PANEL,
        tuple(
            panel.Page(key, label, emoji, _everyone, _text(content))
            for key, label, emoji, content in pages
        ),
    )


def make_banners(billing: Billing) -> Banners:
    """讀不到計費資料時不顯示公告：說明照樣打得開，計費的 fail-closed 在提問時擋。"""

    async def banners(interaction: discord.Interaction) -> Sequence[str]:
        user = user_ref(interaction.user)
        try:
            allowance = await billing.allowance(user.id, interaction.guild_id, user.role_ids)
        except Exception as exc:
            log.warning("help_banners_failed", error=type(exc).__name__)
            return ()
        return () if allowance is None else allowance.banners

    return banners


def make_help_opener(prefixes: PrefixLookup, banners: Banners | None = None) -> HelpOpener:
    """開啟按的人自己的說明面板（ephemeral）；Slash 指令與「📖 完整說明」按鈕共用。"""

    async def open_help(interaction: discord.Interaction, page: str = START) -> None:
        notes = () if banners is None else await banners(interaction)
        help_ = help_panel(await prefixes(interaction.guild_id), notes)
        view = panel.PanelView(help_, "user")
        view.page = help_.page(page, "user") or view.page
        view.origin = interaction
        await interaction.response.send_message(view=view.render(), ephemeral=True)

    return open_help


def open_custom_id(page: str = START) -> str:
    """參數放要開的頁（舊按鈕沒有參數，開第一頁）。"""
    return ids.encode(OPEN, PANEL, page)


def help_prompt(prefixes: Sequence[str]) -> ui.LayoutView:
    """`&說明` 的回覆：「開始使用」的內容 + 開啟完整說明的按鈕。"""
    button = ui.Button[ui.LayoutView](
        style=discord.ButtonStyle.primary,
        label=OPEN_LABEL,
        emoji=OPEN_EMOJI,
        custom_id=open_custom_id(),
    )
    view = ui.LayoutView(timeout=None)
    view.add_item(
        ui.Container(
            ui.TextDisplay(start_text(prefixes)),
            ui.ActionRow(button),
            accent_color=theme.SLATE_BLUE,
        )
    )
    return view


_OPEN_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(OPEN))


def make_help_button(open_help: HelpOpener) -> type[ui.DynamicItem[ui.Button[Any]]]:
    class HelpButton(ui.DynamicItem[ui.Button[Any]], template=_OPEN_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(ui.Button(label=OPEN_LABEL, emoji=OPEN_EMOJI, custom_id=custom_id))
            parsed = ids.decode(custom_id)
            # template 已保證格式正確
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "HelpButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            await open_help(interaction, self.parsed.param or START)

    return HelpButton


def make_help_command(open_help: HelpOpener) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("help", zh_TW="說明"), description="怎麼使用輝盾 AI：指令、對話、附件、記憶"
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def help_(interaction: discord.Interaction) -> None:
        await open_help(interaction, START)

    return help_
