"""Help command cog — ``/幫助`` (slash only)."""

import discord
from discord import app_commands
from discord.ext import commands


class HelpCog(commands.Cog):
    """Show bot commands, features, and usage tips."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    COMMANDS = [
        ("/對話", "跟 AI 對話（支援文字、圖片、檔案）"),
        ("/設定", "管理個人功能開關（記憶、網頁搜尋、生圖、程式碼）"),
        ("/狀態", "查看系統狀態與 API 延遲"),
        ("/幫助", "顯示此說明"),
        ("/管理", "開發者控制面板（僅開發者可用）"),
    ]

    FEATURES = [
        ("🧠", "記憶", True),
        ("🔍", "網頁搜尋", False),
        ("🎨", "生圖", True),
        ("📝", "程式碼", True),
        ("🧮", "計算", None),
        ("🌤️", "天氣警報", None),
        ("📊", "天氣預報", None),
        ("📡", "即時觀測", None),
        ("📋", "停班課查詢", None),
        ("🕷️", "網頁擷取", None),
        ("ℹ️", "Discord 資訊查詢", None),
    ]

    @app_commands.command(name="幫助", description="顯示所有可用功能與指令說明")
    async def help_command(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="🛡️ 輝盾AI 使用說明",
            color=discord.Color.blurple(),
        )

        commands_text = "\n".join(
            f"**`{name}`** — {desc}" for name, desc in self.COMMANDS
        )
        embed.add_field(name="指令列表", value=commands_text, inline=False)

        feature_lines = []
        for emoji, label, default in self.FEATURES:
            if default is True:
                status = "✅ 預設開啟"
            elif default is False:
                status = "⏹️ 預設關閉"
            else:
                status = ""
            feature_lines.append(f"{emoji} **{label}** {status}".strip())
        embed.add_field(
            name="功能一覽",
            value="\n".join(feature_lines),
            inline=False,
        )

        embed.add_field(
            name="💡 提示",
            value="個人功能可透過 `/設定` 開啟或關閉。關閉**網頁搜尋**不影響天氣查詢、計算等其他功能。",
            inline=False,
        )

        await interaction.response.send_message(embed=embed)
