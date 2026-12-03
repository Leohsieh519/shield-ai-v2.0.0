"""User settings panel — ``/設定`` (slash only)."""

import logging

import discord
from discord import app_commands
from discord.ext import commands

from core.data_manager import DataManager

logger = logging.getLogger(__name__)


class UserSettingsCog(commands.Cog):
    """Per-user preference panel — toggle memory, image gen, search, code."""

    SETTINGS = [
        ("memory", "🧠", "記憶功能"),
        ("image", "🎨", "生圖功能"),
        ("search", "🔍", "網頁搜尋"),
        ("code", "📝", "程式碼功能"),
    ]

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="設定", description="管理個人 AI 功能設定")
    async def user_settings(self, interaction: discord.Interaction) -> None:
        """Show user settings panel."""
        user_id = str(interaction.user.id)
        prefs = DataManager.get_user_prefs(user_id)

        embed = self._build_embed(prefs)
        view = SettingsView(user_id, prefs, bot=self.bot)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    def _build_embed(self, prefs: dict[str, bool]) -> discord.Embed:
        embed = discord.Embed(
            title="⚙️ 個人設定",
            description="選擇下方選單切換功能開關",
            color=discord.Color.blurple(),
        )
        for key, emoji, label in self.SETTINGS:
            status = "🟢 開啟" if prefs.get(key, True) else "🔴 關閉"
            embed.add_field(name=f"{emoji} {label}", value=status, inline=True)
        return embed


class SettingsView(discord.ui.View):
    """Dropdown-based settings panel with memory management."""

    def __init__(self, user_id: str, prefs: dict[str, bool], bot=None) -> None:
        super().__init__(timeout=120)
        self.user_id = user_id
        self.prefs = prefs
        self.bot = bot

        options = [
            discord.SelectOption(
                label=label,
                value=key,
                emoji=emoji,
                description=f"目前: {'開啟' if prefs.get(key, True) else '關閉'}",
            )
            for key, emoji, label in UserSettingsCog.SETTINGS
        ]
        select = discord.ui.Select(
            placeholder="選擇要切換的設定...",
            options=options,
            min_values=1, max_values=1,
        )
        select.callback = self._on_select
        self.add_item(select)

        delete_btn = discord.ui.Button(label="🗑️ 刪除我的記憶", style=discord.ButtonStyle.danger, row=1)
        delete_btn.callback = self._on_delete_memory
        self.add_item(delete_btn)

    async def _on_select(self, interaction: discord.Interaction) -> None:
        key = interaction.data["values"][0]  # type: ignore[index]
        current = self.prefs.get(key, True)
        DataManager.set_user_pref(self.user_id, key, not current)
        self.prefs = DataManager.get_user_prefs(self.user_id)

        # Rebuild the embed
        cog = UserSettingsCog  # just for _build_embed access
        embed = discord.Embed(
            title="⚙️ 個人設定",
            description="選擇下方選單切換功能開關",
            color=discord.Color.blurple(),
        )
        for k, emoji, label in cog.SETTINGS:
            status = "🟢 開啟" if self.prefs.get(k, True) else "🔴 關閉"
            embed.add_field(name=f"{emoji} {label}", value=status, inline=True)

        # Update select options descriptions
        for opt in self.children[0].options:  # type: ignore[union-attr]
            if opt.value in self.prefs:
                opt.description = f"目前: {'開啟' if self.prefs[opt.value] else '關閉'}"

        await interaction.response.edit_message(embed=embed, view=self)

    async def _on_delete_memory(self, interaction: discord.Interaction) -> None:
        """Delete user's conversation memory."""
        if not self.bot or not hasattr(self.bot, "memory"):
            await interaction.response.send_message("記憶系統不可用。", ephemeral=True)
            return

        self.bot.memory.clear(self.user_id)
        logger.info("User %s deleted their memory", self.user_id)

        embed = discord.Embed(
            title="🗑️ 記憶已清除",
            description="你的對話記錄、摘要和長期記憶已全部刪除。",
            color=discord.Color.green(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(UserSettingsCog(bot))
