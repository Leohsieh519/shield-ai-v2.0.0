"""分享到伺服器的 Skill 的審核與下架（06 §3.4、#322、#651）。

- **核准、拒絕只有 Developer 可以**：`/admin` →「🛡️ 審查」→「🧩 技能審核」（`SkillAdminView`），
  列出所有伺服器的。
- 伺服器管理員在 `/伺服器設定` 的「技能」頁只看得到已核准的，可以下架。
- 選一個分享後另外開一則 ephemeral 訊息顯示**完整內容**，看過才能按按鈕。
- 每次按按鈕都再檢查權限；處理時用分享的編號，重新送審會換新的編號，
  所以不會核准到沒看過的內容。
- 內文放在程式碼區塊裡原樣顯示：連結、劇透等 Markdown 不會藏住真正的文字。
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import discord
import structlog
from discord import ui

from shield_ai.adapters.discord.errors import DISCORD_ERRORS, reason
from shield_ai.adapters.discord.ui import panel, theme
from shield_ai.skills import UserSkills
from shield_ai.skills.custom import MAX_PER_GUILD, SHARE_MISSING
from shield_ai.storage.skill_shares import APPROVED, Share

log = structlog.get_logger(__name__)

MAX_OPTIONS = 25
"""選單最多幾個選項。"""
DENIED = "⛔ 只有有「管理伺服器」權限的人可以下架技能。"

Open = Callable[[discord.Interaction, int], Awaitable[None]]
Check = Callable[[discord.Interaction], Awaitable[bool]]
"""能不能按按鈕；不能時由它回覆原因。"""


def server_text(pending: int, approved: int) -> str:
    """`/伺服器設定` 的「技能」頁。"""
    return "\n".join(
        [
            "## 🧩 技能",
            f"等待審核：{pending} 個　已核准：{approved} / {MAX_PER_GUILD} 個",
            "",
            "・成員用 `/技能 分享` 送審，由輝盾的開發者審核，核准後這個伺服器的所有人都能用",
            "・選一個已核准的技能，可以查看完整內容或下架",
            "・作者之後修改內容要重新送審，核准前伺服器用的是舊的版本",
        ]
    )


def admin_text(pending: Sequence[Share], approved: Sequence[Share]) -> str:
    """`/admin` 的「🧩 技能審核」。"""
    more = f"（先列出最早的 {MAX_OPTIONS} 個）" if len(pending) >= MAX_OPTIONS else ""
    return "\n".join(
        [
            "## 🧩 技能審核",
            f"等待審核：{len(pending)} 個{more}" if pending else "沒有等待審核的技能。",
            "",
            "・選一個技能查看完整內容，再決定核准、拒絕或下架",
            "・核准後只有送審的那個伺服器能用；伺服器管理員也可以自己下架",
            f"-# 已核准的只列最近 {MAX_OPTIONS} 個。每個決定都寫進稽核日誌。" if approved else "",
        ]
    ).rstrip()


def _code(text: str) -> str:
    # 內文自己的 ``` 會提早結束程式碼區塊：換成長得像的字元，長度不變
    return f"```\n{text.replace('```', 'ˋˋˋ')}\n```"


def share_embed(share: Share, guild: str | None = None) -> discord.Embed:
    """完整內容。說明欄位上限 4096 字，內文最多 4000 字，放得下。"""
    embed = discord.Embed(
        title=discord.utils.escape_markdown(share.name), description=_code(share.body)
    )
    embed.add_field(name="什麼時候使用", value=_code(share.description), inline=False)
    embed.add_field(name="作者", value=f"<@{share.owner_id}>")
    embed.add_field(name="狀態", value="已核准" if share.status == APPROVED else "等待審核")
    if guild is not None:
        embed.add_field(name="伺服器", value=discord.utils.escape_markdown(guild))
    return embed


def share_select(
    custom_id: str,
    placeholder: str,
    shares: Sequence[Share],
    open_: Open,
    describe: Callable[[Share], str] = lambda s: s.description,
) -> ui.ActionRow[Any]:
    """`shares` 不能是空的（Discord 不接受沒有選項的選單）。"""
    pick = ui.Select[Any](
        custom_id=custom_id,
        placeholder=placeholder,
        options=[
            discord.SelectOption(label=s.name, description=describe(s)[:100], value=str(s.id))
            for s in shares[:MAX_OPTIONS]
        ],
    )

    async def picked(interaction: discord.Interaction) -> None:
        data: dict[str, Any] = dict(interaction.data or {})
        await open_(interaction, int(next(iter(data.get("values") or []), 0)))

    pick.callback = picked  # type: ignore[method-assign]
    return ui.ActionRow(pick)


async def open_share(
    interaction: discord.Interaction,
    skills: UserSkills,
    share: Share | None,
    check: Check,
    on_change: Callable[[], Awaitable[None]],
    guild: str | None = None,
) -> None:
    """`share` 要是剛讀的：面板開著的時候可能已經重新送審或處理過（這時是 None）。"""
    if share is None:
        await interaction.response.send_message(SHARE_MISSING, ephemeral=True)
        return
    await interaction.response.send_message(
        embed=share_embed(share, guild),
        view=ReviewView(skills, share, check, on_change),
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


def manager_of(guild_id: int) -> Check:
    """伺服器管理員下架自己伺服器的。"""

    async def check(interaction: discord.Interaction) -> bool:
        if interaction.guild_id == guild_id and interaction.permissions.manage_guild:
            return True
        await interaction.response.send_message(DENIED, ephemeral=True)
        return False

    return check


class ReviewView(ui.View):
    """等待中的：核准、拒絕；已核准的：下架。誰能按由 `check` 決定。"""

    def __init__(
        self,
        skills: UserSkills,
        share: Share,
        check: Check,
        on_change: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(timeout=panel.TIMEOUT_S)
        self._skills, self._share, self._check = skills, share, check
        self._on_change = on_change
        if share.status == APPROVED:
            self.remove_item(self.approve)
            self.remove_item(self.reject)
        else:
            self.remove_item(self.unshare)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self._check(interaction)

    @ui.button(label="核准", emoji="✅", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        await self._decide(interaction, self._skills.approve, "✅ 已核准，那個伺服器的人都能用")

    @ui.button(label="拒絕", emoji="✖️", style=discord.ButtonStyle.danger)
    async def reject(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        await self._decide(interaction, self._skills.reject, "已拒絕")

    @ui.button(label="下架", emoji="🗑", style=discord.ButtonStyle.danger)
    async def unshare(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        await self._decide(interaction, self._skills.unshare, "🗑 已下架，那個伺服器不能再用")

    async def _decide(
        self,
        interaction: discord.Interaction,
        action: Callable[..., Awaitable[str | None]],
        ok: str,
    ) -> None:
        problem = await action(self._share.guild_id, self._share.id, actor_id=interaction.user.id)
        name = discord.utils.escape_markdown(self._share.name)
        if problem is None:
            await interaction.response.edit_message(content=f"{ok}：「{name}」。", view=None)
        else:
            # 同名、數量已滿時處理完別的還能再按，所以留著按鈕
            await interaction.response.edit_message(content=f"⚠️ {problem}")
        await self._on_change()


def guild_name(interaction: discord.Interaction, guild_id: int) -> str:
    guild = interaction.client.get_guild(guild_id)
    return guild.name if guild is not None else f"伺服器 {guild_id}"


class SkillAdminView(ui.LayoutView):
    """`/admin` →「🛡️ 審查」→「🧩 技能審核」：所有伺服器的分享。`check` 每次重查 Developer。"""

    def __init__(self, skills: UserSkills, check: Check) -> None:
        super().__init__(timeout=panel.TIMEOUT_S)
        self._skills, self._check = skills, check
        self._origin: discord.Interaction | None = None
        self.pending: list[Share] = []
        self.approved: list[Share] = []

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self._check(interaction)

    async def show(self, interaction: discord.Interaction) -> None:
        self._origin = interaction
        await self._load()
        await interaction.response.send_message(view=self.render(), ephemeral=True)

    async def _load(self) -> None:
        self.pending, self.approved = await self._skills.everywhere(MAX_OPTIONS)

    def render(self) -> "SkillAdminView":
        assert self._origin is not None  # `show` 先設定
        origin = self._origin
        self.clear_items()
        items: list[ui.Item[Any]] = [ui.TextDisplay(admin_text(self.pending, self.approved))]
        for action, placeholder, shares in (
            ("pending", "查看等待審核的技能…", self.pending),
            ("approved", "查看已核准的技能…", self.approved),
        ):
            if shares:
                items.append(
                    share_select(
                        f"admin:skills:{action}",
                        placeholder,
                        shares,
                        self._open,
                        lambda s: f"{guild_name(origin, s.guild_id)}｜{s.description}",
                    )
                )
        reload = ui.Button[Any](label="🔄 重新整理", custom_id="admin:skills:reload")
        reload.callback = self._reload  # type: ignore[method-assign]
        self.add_item(ui.Container(*items, ui.ActionRow(reload), accent_color=theme.SLATE_BLUE))
        return self

    async def _reload(self, interaction: discord.Interaction) -> None:
        await self._load()
        await interaction.response.edit_message(view=self.render())

    async def _open(self, interaction: discord.Interaction, share_id: int) -> None:
        await self._load()
        share = next((s for s in [*self.pending, *self.approved] if s.id == share_id), None)
        guild = None if share is None else guild_name(interaction, share.guild_id)
        await open_share(interaction, self._skills, share, self._check, self._changed, guild)

    async def _changed(self) -> None:
        """處理完一個之後更新清單。"""
        assert self._origin is not None
        await self._load()
        try:
            await self._origin.edit_original_response(view=self.render())
        except DISCORD_ERRORS as exc:
            log.warning("更新技能審核失敗", status=reason(exc))
