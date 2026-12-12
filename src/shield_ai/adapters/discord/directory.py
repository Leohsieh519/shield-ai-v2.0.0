"""`discord_lookup` 工具的查詢（#215）：只回傳提問者自己在 Discord 上也看得到的資訊。

- 使用者：任何人的名稱（Discord 本來就公開）；在目前伺服器裡的話用伺服器暱稱。
- 伺服器：只有目前的伺服器。
- 頻道：只有目前伺服器裡、提問者有檢視權限的；私人討論串一律不查。
"""

import discord

from shield_ai.tools.base import ToolContext
from shield_ai.tools.builtin.discord_lookup import Target


class Directory:
    """工具在 bot 之前建立，所以 bot 建好後才由 `app/runner.py` 放進 `client`。"""

    def __init__(self) -> None:
        self.client: discord.Client | None = None

    async def lookup(self, target: Target, target_id: int, ctx: ToolContext) -> str | None:
        client = self.client
        if client is None:
            return None
        guild = None if ctx.scope.guild_id is None else client.get_guild(ctx.scope.guild_id)
        if target == "user":
            user = await _member(guild, target_id) or await _user(client, target_id)
            if user is None:
                return None
            return f"使用者：{user.name}（顯示名稱：{user.display_name}），ID：{user.id}"
        if guild is None:
            return None
        if target == "guild":
            if guild.id != target_id:
                return None
            return f"伺服器：{guild.name}，ID：{guild.id}，成員：{guild.member_count} 人"
        channel = guild.get_channel_or_thread(target_id)
        if channel is None or channel.type is discord.ChannelType.private_thread:
            return None
        asker = await _member(guild, ctx.user.id)
        if asker is None or not channel.permissions_for(asker).view_channel:
            return None
        return f"頻道：{channel.name}，ID：{channel.id}，類型：{channel.type}"


async def _member(guild: discord.Guild | None, user_id: int) -> discord.Member | None:
    """沒有開 members intent，快取裡通常沒有，要向 Discord 查。"""
    if guild is None:
        return None
    try:
        return guild.get_member(user_id) or await guild.fetch_member(user_id)
    except discord.NotFound:
        return None


async def _user(client: discord.Client, user_id: int) -> discord.User | None:
    try:
        return await client.fetch_user(user_id)
    except discord.NotFound:
        return None
