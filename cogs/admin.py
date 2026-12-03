"""Developer control panel — ``/管理`` (slash only)."""

import os
import logging

import discord
from discord import app_commands
from discord.ext import commands

from core.data_manager import DataManager
from core.stats import StatsTracker

logger = logging.getLogger(__name__)


def is_developer(interaction: discord.Interaction) -> bool:
    """Check if the user is listed in ``DEVELOPER_IDS`` env var."""
    dev_ids = [
        d.strip()
        for d in os.getenv("DEVELOPER_IDS", "").split(",")
        if d.strip()
    ]
    return str(interaction.user.id) in dev_ids


class AdminCog(commands.Cog):
    """Developer panel — slash commands only, restricted to DEVELOPER_IDS."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    # ── /管理 features ──

    @app_commands.command(name="管理", description="開發者控制面板")
    @app_commands.check(is_developer)
    async def admin_panel(self, interaction: discord.Interaction) -> None:
        """Main developer panel with tab-style navigation."""
        await interaction.response.defer()

        view = AdminView()
        embed = view._make_embed()
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    # ── /狀態 ──

    @app_commands.command(name="狀態", description="查看系統狀態")
    async def status(self, interaction: discord.Interaction) -> None:
        """Show bot system status."""
        await interaction.response.defer()

        bot = self.bot

        # ── API latency measurements ──
        api_latencies: dict[str, str] = {}
        for name, client in [("Agnes", bot.agnes), ("NVIDIA", bot.nim), ("Exa", bot.exa)]:
            try:
                secs = await client.ping()
                api_latencies[name] = f"{secs*1000:.0f}ms"
            except Exception:
                api_latencies[name] = "❌ 逾時"

        uid = str(interaction.user.id)
        limits = DataManager.get_limits()
        limit = limits["specific_limits"].get(uid) or limits["global_daily_limit"]
        search_used = bot.stats.get_user_search_today(uid)

        embed = discord.Embed(
            title="📊 系統狀態",
            color=discord.Color.blue(),
        )

        # ── 所有人可見 ──
        embed.add_field(name="📡 Discord 延遲", value=f"{bot.latency*1000:.0f}ms", inline=True)
        embed.add_field(name="📊 我今日已用", value=f"{bot.stats.get_user_today(uid)} 次", inline=True)
        if not is_developer(interaction):
            embed.add_field(name="📋 搜尋剩餘", value=f"{max(0, limit - search_used)} / {limit} 次" if limit > 0 else "無限制", inline=True)
        embed.add_field(name="", value="", inline=False)
        for name, val in api_latencies.items():
            embed.add_field(name=f"⚡ {name}", value=val, inline=True)

        # ── 開發者額外欄位 ──
        if is_developer(interaction):
            embed.add_field(name="", value="", inline=False)
            embed.add_field(name="🖥️ 伺服器數", value=str(len(bot.guilds)), inline=True)
            embed.add_field(name="👥 總用戶數", value=str(len(bot.users)), inline=True)
            embed.add_field(name="📈 今日總請求", value=str(bot.stats.get_total_today()), inline=True)
            embed.add_field(name="👥 今日不重複用戶", value=str(bot.stats.get_unique_users_today()), inline=True)

            features = DataManager.get_features()
            enabled = sum(1 for v in features.values() if v)
            embed.add_field(name="🔧 啟用功能", value=f"{enabled}/{len(features)}", inline=True)
            embed.add_field(name="🧠 記憶總訊息數", value=str(bot.memory.total_messages()), inline=True)
            embed.add_field(name="🧠 記憶總用戶數", value=str(bot.memory.total_users()), inline=True)
            embed.add_field(name="📋 全域每日限額", value=f"{limits['global_daily_limit']} 次", inline=True)
            embed.add_field(name="📋 特定限額用戶", value=f"{len(limits['specific_limits'])} 人", inline=True)

        await interaction.followup.send(embed=embed)


class ListManageModal(discord.ui.Modal):
    """Modal for adding/removing whitelist or blacklist entries."""

    id_input = discord.ui.TextInput(label="Discord ID", placeholder="完整數字 ID")

    def __init__(self, list_type: str, action: str, type_: str, view) -> None:
        label = "白名單" if list_type == "whitelist" else "黑名單"
        type_label = {"users": "使用者", "guilds": "伺服器", "channels": "頻道"}.get(type_, type_)
        title = f"{'新增' if action == 'add' else '移除'} {label} - {type_label}"
        super().__init__(title=title)
        self.list_type = list_type
        self.action = action
        self.type_ = type_
        self.view = view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        id_ = self.id_input.value.strip()

        if self.list_type == "whitelist":
            if self.action == "add":
                DataManager.add_whitelist(id_, self.type_)
            else:
                DataManager.remove_whitelist(id_, self.type_)
        else:
            if self.action == "add":
                DataManager.add_blacklist(id_, self.type_)
            else:
                DataManager.remove_blacklist(id_, self.type_)

        self.view._rebuild()
        embed = self.view._make_embed()
        await interaction.response.edit_message(embed=embed, view=self.view)


class AdminView(discord.ui.View):
    """Multi-page developer panel with tab-style navigation."""

    def __init__(self) -> None:
        super().__init__(timeout=120)
        self.page = "features"
        self.wl_type = "users"
        self.bl_type = "users"
        self._rebuild()

    def _rebuild(self) -> None:
        self.clear_items()
        self._add_page_selector()
        if self.page == "features":
            self._add_features_items()
        elif self.page == "access":
            self._add_access_items()
        elif self.page == "whitelist":
            self._add_whitelist_items()
        elif self.page == "blacklist":
            self._add_blacklist_items()
        elif self.page == "limits":
            self._add_limits_items()

    # ── page selector ──

    def _add_page_selector(self) -> None:
        options = [
            discord.SelectOption(label="功能開關", value="features", emoji="🔧", default=self.page == "features"),
            discord.SelectOption(label="存取控制", value="access", emoji="🔒", default=self.page == "access"),
            discord.SelectOption(label="白名單", value="whitelist", emoji="✅", default=self.page == "whitelist"),
            discord.SelectOption(label="黑名單", value="blacklist", emoji="⛔", default=self.page == "blacklist"),
            discord.SelectOption(label="限額", value="limits", emoji="📊", default=self.page == "limits"),
        ]
        selector = discord.ui.Select(placeholder="選擇頁面...", options=options)
        selector.callback = self._on_page_select
        self.add_item(selector)

    async def _on_page_select(self, interaction: discord.Interaction) -> None:
        self.page = interaction.data["values"][0]
        self._rebuild()
        embed = self._make_embed()
        await interaction.response.edit_message(embed=embed, view=self)

    # ── features page ──

    def _add_features_items(self) -> None:
        toggle = discord.ui.Select(
            placeholder="切換功能開關...",
            options=[
                discord.SelectOption(label="聊天", value="chat_enabled", emoji="💬"),
                discord.SelectOption(label="網頁搜尋", value="search_enabled", emoji="🔍"),
                discord.SelectOption(label="生圖", value="image_enabled", emoji="🎨"),
                discord.SelectOption(label="圖編輯", value="edit_image_enabled", emoji="🖼️"),
                discord.SelectOption(label="程式碼", value="code_enabled", emoji="📝"),
                discord.SelectOption(label="審查", value="moderation_enabled", emoji="🛡️"),
                discord.SelectOption(label="記憶", value="memory_enabled", emoji="🧠"),
                discord.SelectOption(label="計算", value="calculate_enabled", emoji="🧮"),
                discord.SelectOption(label="Discord 資訊", value="discord_info_enabled", emoji="ℹ️"),
                discord.SelectOption(label="天氣警報", value="weather_alerts_enabled", emoji="🌤️"),
                discord.SelectOption(label="天氣預報", value="forecast_enabled", emoji="📊"),
                discord.SelectOption(label="即時觀測", value="observation_enabled", emoji="📡"),
                discord.SelectOption(label="停班課", value="work_suspension_enabled", emoji="📋"),
                discord.SelectOption(label="爬蟲", value="crawler_enabled", emoji="🕷️"),
                discord.SelectOption(label="識圖", value="vision_enabled", emoji="👁️"),
            ],
        )
        toggle.callback = self._on_toggle
        self.add_item(toggle)

    async def _on_toggle(self, interaction: discord.Interaction) -> None:
        key = interaction.data["values"][0]
        current = DataManager.get_features().get(key, True)
        DataManager.set_feature(key, not current)
        embed = self._make_embed()
        await interaction.response.edit_message(embed=embed, view=self)

    # ── access control page ──

    def _add_access_items(self) -> None:
        toggle = discord.ui.Select(
            placeholder="切換開關...",
            options=[
                discord.SelectOption(label="存取控制", value="access_control_enabled", emoji="🔒"),
            ],
        )
        toggle.callback = self._on_toggle
        self.add_item(toggle)

    # ── whitelist page ──

    def _add_whitelist_items(self) -> None:
        type_select = discord.ui.Select(
            placeholder="選擇類型...",
            options=[
                discord.SelectOption(label="使用者", value="users", default=self.wl_type == "users"),
                discord.SelectOption(label="伺服器", value="guilds", default=self.wl_type == "guilds"),
            ],
        )
        type_select.callback = self._on_wl_type_select
        self.add_item(type_select)

        add_btn = discord.ui.Button(label="➕ 新增", style=discord.ButtonStyle.success)
        add_btn.callback = self._on_whitelist_add
        self.add_item(add_btn)
        remove_btn = discord.ui.Button(label="➖ 移除", style=discord.ButtonStyle.danger)
        remove_btn.callback = self._on_whitelist_remove
        self.add_item(remove_btn)

    async def _on_wl_type_select(self, interaction: discord.Interaction) -> None:
        self.wl_type = interaction.data["values"][0]
        self._rebuild()
        embed = self._make_embed()
        await interaction.response.edit_message(embed=embed, view=self)

    async def _on_whitelist_add(self, interaction: discord.Interaction) -> None:
        modal = ListManageModal(list_type="whitelist", action="add", type_=self.wl_type, view=self)
        await interaction.response.send_modal(modal)

    async def _on_whitelist_remove(self, interaction: discord.Interaction) -> None:
        modal = ListManageModal(list_type="whitelist", action="remove", type_=self.wl_type, view=self)
        await interaction.response.send_modal(modal)

    # ── blacklist page ──

    def _add_blacklist_items(self) -> None:
        type_select = discord.ui.Select(
            placeholder="選擇類型...",
            options=[
                discord.SelectOption(label="使用者", value="users", default=self.bl_type == "users"),
                discord.SelectOption(label="頻道", value="channels", default=self.bl_type == "channels"),
            ],
        )
        type_select.callback = self._on_bl_type_select
        self.add_item(type_select)

        add_btn = discord.ui.Button(label="➕ 新增", style=discord.ButtonStyle.success)
        add_btn.callback = self._on_blacklist_add
        self.add_item(add_btn)
        remove_btn = discord.ui.Button(label="➖ 移除", style=discord.ButtonStyle.danger)
        remove_btn.callback = self._on_blacklist_remove
        self.add_item(remove_btn)

    async def _on_bl_type_select(self, interaction: discord.Interaction) -> None:
        self.bl_type = interaction.data["values"][0]
        self._rebuild()
        embed = self._make_embed()
        await interaction.response.edit_message(embed=embed, view=self)

    async def _on_blacklist_add(self, interaction: discord.Interaction) -> None:
        modal = ListManageModal(list_type="blacklist", action="add", type_=self.bl_type, view=self)
        await interaction.response.send_modal(modal)

    async def _on_blacklist_remove(self, interaction: discord.Interaction) -> None:
        modal = ListManageModal(list_type="blacklist", action="remove", type_=self.bl_type, view=self)
        await interaction.response.send_modal(modal)

    # ── embed builder ──

    def _make_embed(self) -> discord.Embed:
        if self.page == "features":
            return self._make_features_embed()
        elif self.page == "access":
            return self._make_access_embed()
        elif self.page == "whitelist":
            return self._make_whitelist_embed()
        elif self.page == "blacklist":
            return self._make_blacklist_embed()
        elif self.page == "limits":
            return self._make_limits_embed()
        return discord.Embed(title="錯誤", color=discord.Color.red())

    def _make_features_embed(self) -> discord.Embed:
        features = DataManager.get_features()
        embed = discord.Embed(
            title="🛠️ 開發者控制面板",
            description="管理全域功能開關",
            color=discord.Color.green(),
        )
        for key in sorted(features):
            emoji = "✅" if features[key] else "❌"
            label = key.replace("_", " ").title()
            embed.add_field(name=f"{emoji} {label}", value="開啟" if features[key] else "關閉", inline=True)
        return embed

    def _make_access_embed(self) -> discord.Embed:
        features = DataManager.get_features()
        enabled = features.get("access_control_enabled", True)
        wl = DataManager.get_whitelist()
        embed = discord.Embed(
            title="🔒 存取控制",
            color=discord.Color.blue(),
        )
        embed.add_field(name="存取控制", value="✅ 啟用" if enabled else "❌ 停用", inline=False)
        embed.add_field(name="白名單使用者", value=str(len(wl.get("users", []))), inline=True)
        embed.add_field(name="白名單伺服器", value=str(len(wl.get("guilds", []))), inline=True)
        return embed

    def _make_whitelist_embed(self) -> discord.Embed:
        wl = DataManager.get_whitelist()
        users = wl.get("users", [])
        guilds = wl.get("guilds", [])
        embed = discord.Embed(
            title="✅ 白名單",
            description="僅當列表非空時才會啟用限制",
            color=discord.Color.green(),
        )
        embed.add_field(name="使用者", value="、".join(users) if users else "（無）", inline=False)
        embed.add_field(name="伺服器", value="、".join(guilds) if guilds else "（無）", inline=False)
        return embed

    def _make_blacklist_embed(self) -> discord.Embed:
        bl = DataManager.get_blacklist()
        users = bl.get("users", [])
        channels = bl.get("channels", [])
        embed = discord.Embed(
            title="⛔ 黑名單",
            description="黑名單不受存取控制開關影響",
            color=discord.Color.red(),
        )
        embed.add_field(name="使用者", value="、".join(users) if users else "（無）", inline=False)
        embed.add_field(name="頻道", value="、".join(channels) if channels else "（無）", inline=False)
        return embed

    # ── limits page ──

    def _add_limits_items(self) -> None:
        edit_global = discord.ui.Button(label="✏️ 編輯全域限額", style=discord.ButtonStyle.primary)
        edit_global.callback = self._on_edit_global_limit
        self.add_item(edit_global)
        add_specific = discord.ui.Button(label="➕ 新增特定用戶限額", style=discord.ButtonStyle.success)
        add_specific.callback = self._on_add_specific_limit
        self.add_item(add_specific)
        remove_specific = discord.ui.Button(label="➖ 移除特定用戶限額", style=discord.ButtonStyle.danger)
        remove_specific.callback = self._on_remove_specific_limit
        self.add_item(remove_specific)

    async def _on_edit_global_limit(self, interaction: discord.Interaction) -> None:
        modal = GlobalLimitModal(view=self)
        await interaction.response.send_modal(modal)

    async def _on_add_specific_limit(self, interaction: discord.Interaction) -> None:
        modal = SpecificLimitModal(action="add", view=self)
        await interaction.response.send_modal(modal)

    async def _on_remove_specific_limit(self, interaction: discord.Interaction) -> None:
        modal = SpecificLimitModal(action="remove", view=self)
        await interaction.response.send_modal(modal)

    def _make_limits_embed(self) -> discord.Embed:
        limits = DataManager.get_limits()
        embed = discord.Embed(
            title="📊 限額管理",
            description="管理搜尋功能的使用限額",
            color=discord.Color.blue(),
        )
        embed.add_field(name="🌐 全域每日限額", value=f"{limits['global_daily_limit']} 次", inline=False)
        specific = limits.get("specific_limits", {})
        if specific:
            lines = [f"<@{uid}>：{n} 次" for uid, n in specific.items()]
            embed.add_field(name="👤 特定用戶限額", value="\n".join(lines), inline=False)
        else:
            embed.add_field(name="👤 特定用戶限額", value="（無）", inline=False)
        return embed


class GlobalLimitModal(discord.ui.Modal):
    count = discord.ui.TextInput(label="全域每日限額", placeholder="輸入次數（0=不限）")

    def __init__(self, view) -> None:
        limits = DataManager.get_limits()
        self.count.default = str(limits["global_daily_limit"])
        super().__init__(title="編輯全域每日限額")
        self.view = view

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            val = int(self.count.value.strip())
        except ValueError:
            await interaction.response.send_message("請輸入有效的數字。", ephemeral=True)
            return
        DataManager.set_global_daily_limit(val)
        self.view._rebuild()
        embed = self.view._make_embed()
        await interaction.response.edit_message(embed=embed, view=self.view)


class SpecificLimitModal(discord.ui.Modal):
    uid_input = discord.ui.TextInput(label="Discord ID", placeholder="完整數字 ID")
    limit_input = discord.ui.TextInput(label="限額（次數）", placeholder="0=不限", required=False)

    def __init__(self, action: str, view) -> None:
        self.action = action
        title = "新增特定用戶限額" if action == "add" else "移除特定用戶限額"
        super().__init__(title=title)
        self.view = view
        if action == "remove":
            self.limit_input.required = False
            self.limit_input.placeholder = "不填（移除用）"

    async def on_submit(self, interaction: discord.Interaction) -> None:
        uid = self.uid_input.value.strip()
        if self.action == "add":
            try:
                val = int(self.limit_input.value.strip()) if self.limit_input.value.strip() else 0
            except ValueError:
                await interaction.response.send_message("請輸入有效的數字。", ephemeral=True)
                return
            DataManager.set_specific_limit(uid, val)
        else:
            DataManager.remove_specific_limit(uid)
        self.view._rebuild()
        embed = self.view._make_embed()
        await interaction.response.edit_message(embed=embed, view=self.view)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminCog(bot))
