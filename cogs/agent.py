"""Agent cog — hybrid command for all user interactions."""

import logging
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from core.agent import AgentCoordinator
from core.concurrency import with_concurrency

logger = logging.getLogger(__name__)

_REPLY_WINDOW_SECONDS = 300  # 5 minutes


CODE_EXTS = {"py", "js", "html", "css", "ts", "sql", "txt", "md"}


class AgentCog(commands.Cog):
    """Hybrid command: ``!對話`` (prefix) ``/對話`` (slash), plus reply-to-continue."""

    def __init__(self, bot: commands.Bot, coordinator: AgentCoordinator) -> None:
        self.bot = bot
        self.coordinator = coordinator

    async def _get_code_context(self, message: discord.Message) -> str | None:
        """Check if *message* replies to a bot message with a code attachment.
        Returns a string like ``用戶上次的程式碼：xxx.html\n下載網址：{url}``."""
        ref = message.reference
        if not ref or not ref.message_id:
            return None
        try:
            ref_msg = await message.channel.fetch_message(ref.message_id)
        except (discord.NotFound, discord.Forbidden):
            return None
        if ref_msg.author != self.bot.user:
            return None
        for att in ref_msg.attachments:
            ext = att.filename.rsplit(".", 1)[-1].lower() if "." in att.filename else ""
            if ext in CODE_EXTS:
                return f"用戶上次的程式碼：{att.filename}\n下載網址：{att.url}"
        return None

    @commands.Cog.listener("on_message")
    async def on_reply_to_bot(self, message: discord.Message) -> None:
        """Auto-process replies to the bot's messages as conversation continuation."""
        if message.author.bot or not message.content:
            return

        ref = message.reference
        if not ref or not ref.message_id:
            return

        try:
            ref_msg = await message.channel.fetch_message(ref.message_id)
        except (discord.NotFound, discord.Forbidden):
            return

        if ref_msg.author != self.bot.user:
            return

        # Time window check
        now = datetime.now(timezone.utc)
        if ref_msg.created_at:
            age = (now - ref_msg.created_at).total_seconds()
            if age > _REPLY_WINDOW_SECONDS:
                return

        # Inject code context if replying to a code attachment
        ctx = await self._get_code_context(message)
        msg = (ctx + "\n" + message.content) if ctx else message.content

        # Avoid re-triggering on the bot's own response
        async with message.channel.typing():
            result = await self.coordinator.process_message(
                user_id=str(message.author.id),
                user_name=message.author.display_name,
                message=msg,
                images=list(message.attachments) or None,
                guild_id=str(message.guild.id) if message.guild else None,
                guild_name=message.guild.name if message.guild else None,
                channel_name=getattr(message.channel, "name", None),
            )

        if result and result.get("embed"):
            await message.reply(
                embed=result["embed"],
                files=result.get("attachments", []),
            )

    @commands.hybrid_command(
        name="對話",
        description="跟 AI 助手對話 (支援文字、圖片、檔案分析與生成)",
    )
    @app_commands.describe(
        message="想說什麼？",
        image="上傳圖片或檔案（選填）",
    )
    @commands.cooldown(1, 3, commands.BucketType.user)
    async def dialog(
        self,
        ctx: commands.Context,
        *,
        message: str,
        image: discord.Attachment | None = None,
    ) -> None:
        """Unified agent command — works as ``!對話`` or ``/對話``."""
        # Collect attachments (dedup by attachment id)
        seen: set[int] = set()
        attachments: list[discord.Attachment] = []
        if image and image.id not in seen:
            seen.add(image.id)
            attachments.append(image)
        if ctx.message.attachments:
            for a in ctx.message.attachments:
                if a.id not in seen:
                    seen.add(a.id)
                    attachments.append(a)

        # Determine if this is a slash or prefix invocation
        if ctx.interaction:
            await ctx.interaction.response.defer()
            await self._handle_slash(ctx.interaction, message, attachments)
        else:
            await self._handle_prefix(ctx, message, attachments)

    async def _handle_prefix(
        self,
        ctx: commands.Context,
        message: str,
        attachments: list[discord.Attachment],
    ) -> None:
        """Prefix (``!對話``) response path."""
        ctx_code = await self._get_code_context(ctx.message)
        msg = (ctx_code + "\n" + message) if ctx_code else message
        async with ctx.typing():
            result = await with_concurrency(
                ctx.author.id,
                self.coordinator.process_message,
                user_id=str(ctx.author.id),
                user_name=ctx.author.display_name,
                message=msg,
                images=attachments or None,
                guild_id=str(ctx.guild.id) if ctx.guild else None,
                guild_name=ctx.guild.name if ctx.guild else None,
                channel_name=getattr(ctx.channel, "name", None),
            )

        if result and result.get("embed"):
            await ctx.reply(
                embed=result["embed"],
                files=result.get("attachments", []),
            )
        else:
            await ctx.reply("發生錯誤，請稍後再試。", mention_author=False)

    async def _handle_slash(
        self,
        interaction: discord.Interaction,
        message: str,
        attachments: list[discord.Attachment],
    ) -> None:
        """Slash (``/對話``) response path."""
        result = await with_concurrency(
            interaction.user.id,
            self.coordinator.process_message,
            user_id=str(interaction.user.id),
            user_name=interaction.user.display_name,
            message=message,
            images=attachments or None,
            guild_id=str(interaction.guild_id) if interaction.guild_id else None,
            guild_name=interaction.guild.name if interaction.guild else None,
            channel_name=getattr(interaction.channel, "name", None),
        )

        if result and result.get("embed"):
            embed = result["embed"]
            files = result.get("attachments", [])
            try:
                await interaction.edit_original_response(embed=embed)
                if files:
                    await interaction.followup.send(files=files)
            except discord.HTTPException:
                try:
                    await interaction.followup.send(embed=embed, files=files)
                except discord.HTTPException:
                    logger.warning("Slash response failed: interaction expired")
        else:
            try:
                await interaction.followup.send("發生錯誤，請稍後再試。")
            except discord.HTTPException:
                logger.warning("Slash error response failed: interaction expired")

    @dialog.error
    async def dialog_error(
        self,
        ctx: commands.Context,
        error: commands.CommandError,
    ) -> None:
        """Handle command errors."""
        if isinstance(error, commands.CommandOnCooldown):
            embed = discord.Embed(
                title="⏳ 冷卻中",
                description=f"請等一下再試！({error.retry_after:.1f} 秒)",
                color=discord.Color.yellow(),
            )
            await ctx.reply(embed=embed, delete_after=5, mention_author=False)
        else:
            logger.error(f"dialog command error: {error}")
            embed = discord.Embed(
                title="❌ 錯誤",
                description="處理您的請求時發生未知錯誤。",
                color=discord.Color.red(),
            )
            try:
                await ctx.reply(embed=embed, delete_after=10, mention_author=False)
            except discord.HTTPException:
                if ctx.interaction:
                    logger.info("Interaction expired, cannot send error message")


async def setup(bot: commands.Bot) -> None:
    """Load the cog."""
    coordinator = getattr(bot, "coordinator", None)
    if coordinator is None:
        raise RuntimeError("bot.coordinator not set — load main.py first")
    await bot.add_cog(AgentCog(bot, coordinator))
