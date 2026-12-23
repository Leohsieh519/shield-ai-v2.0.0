"""`/伺服器設定` 的「技能」頁：審核與下架成員分享的 Skill（06 §3.4、#322）。

- 選一個分享後另外開一則 ephemeral 訊息顯示**完整內容**，看過才能按核准、拒絕或下架。
- 每次按按鈕都再檢查「管理伺服器」權限；處理時用分享的編號，重新送審會換新的編號，
  所以不會核准到沒看過的內容。
- 內文放在程式碼區塊裡原樣顯示：連結、劇透等 Markdown 不會藏住真正的文字。
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.ui import panel
from shield_ai.skills import UserSkills
from shield_ai.skills.custom import MAX_PER_GUILD, SHARE_MISSING
from shield_ai.storage.skill_shares import APPROVED, Share

MAX_OPTIONS = 25
"""選單最多幾個選項。"""
DENIED = "⛔ 只有有「管理伺服器」權限的人可以審核技能。"


def review_text(pending: Sequence[Share], approved: Sequence[Share]) -> str:
    more = f"（先列出最早的 {MAX_OPTIONS} 個）" if len(pending) > MAX_OPTIONS else ""
    return "\n".join(
        [
            "## 🧩 技能",
            f"等待審核：{len(pending)} 個{more}　已核准：{len(approved)} / {MAX_PER_GUILD} 個",
            "",
            "・成員用 `/技能 分享` 送審，核准後這個伺服器的所有人都能用",
            "・選一個技能查看完整內容，再決定核准、拒絕或下架",
            "・作者之後修改內容要重新送審，核准前伺服器用的是舊的版本",
        ]
    )


def _code(text: str) -> str:
    # 內文自己的 ``` 會提早結束程式碼區塊：換成長得像的字元，長度不變
    return f"```\n{text.replace('```', 'ˋˋˋ')}\n```"


def share_embed(share: Share) -> discord.Embed:
    """完整內容。說明欄位上限 4096 字，內文最多 4000 字，放得下。"""
    embed = discord.Embed(
        title=discord.utils.escape_markdown(share.name), description=_code(share.body)
    )
    embed.add_field(name="什麼時候使用", value=_code(share.description), inline=False)
    embed.add_field(name="作者", value=f"<@{share.owner_id}>")
    embed.add_field(name="狀態", value="已核准" if share.status == APPROVED else "等待審核")
    return embed


def share_select(
    custom_id: str, placeholder: str, shares: Sequence[Share], open_: "Open"
) -> ui.ActionRow[Any]:
    """`shares` 不能是空的（Discord 不接受沒有選項的選單）。"""
    pick = ui.Select[Any](
        custom_id=custom_id,
        placeholder=placeholder,
        options=[
            discord.SelectOption(label=s.name, description=s.description, value=str(s.id))
            for s in shares[:MAX_OPTIONS]
        ],
    )

    async def picked(interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        await open_(interaction, int(next(iter(data.get("values") or []), 0)))

    pick.callback = picked  # type: ignore[method-assign]
    return ui.ActionRow(pick)


Open = Callable[[discord.Interaction, int], Awaitable[None]]


async def open_share(
    interaction: discord.Interaction,
    skills: UserSkills,
    guild_id: int,
    share_id: int,
    on_change: Callable[[], Awaitable[None]],
) -> None:
    """重新讀一次再顯示：面板開著的時候可能已經重新送審或處理過。"""
    shares = [*await skills.pending(guild_id), *await skills.approved(guild_id)]
    share = next((s for s in shares if s.id == share_id), None)
    if share is None:
        await interaction.response.send_message(SHARE_MISSING, ephemeral=True)
        return
    await interaction.response.send_message(
        embed=share_embed(share),
        view=ReviewView(skills, guild_id, share, on_change),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


class ReviewView(ui.View):
    """等待中的：核准、拒絕；已核准的：下架。"""

    def __init__(
        self,
        skills: UserSkills,
        guild_id: int,
        share: Share,
        on_change: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(timeout=panel.TIMEOUT_S)
        self._skills, self._guild_id, self._share = skills, guild_id, share
        self._on_change = on_change
        if share.status == APPROVED:
            self.remove_item(self.approve)
            self.remove_item(self.reject)
        else:
            self.remove_item(self.unshare)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id == self._guild_id and interaction.permissions.manage_guild:
            return True
        await interaction.response.send_message(DENIED, ephemeral=True)
        return False

    @ui.button(label="核准", emoji="✅", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        await self._decide(interaction, self._skills.approve, "✅ 已核准，這個伺服器的人都能用")

    @ui.button(label="拒絕", emoji="✖️", style=discord.ButtonStyle.danger)
    async def reject(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        await self._decide(interaction, self._skills.reject, "已拒絕")

    @ui.button(label="下架", emoji="🗑", style=discord.ButtonStyle.danger)
    async def unshare(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        await self._decide(interaction, self._skills.unshare, "🗑 已下架，這個伺服器不能再用")

    async def _decide(
        self,
        interaction: discord.Interaction,
        action: Callable[..., Awaitable[str | None]],
        ok: str,
    ) -> None:
        problem = await action(self._guild_id, self._share.id, actor_id=interaction.user.id)
        name = discord.utils.escape_markdown(self._share.name)
        if problem is None:
            await interaction.response.edit_message(content=f"{ok}：「{name}」。", view=None)
        else:
            # 同名、數量已滿時處理完別的還能再按，所以留著按鈕
            await interaction.response.edit_message(content=f"⚠️ {problem}")
        await self._on_change()
