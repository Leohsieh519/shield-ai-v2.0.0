"""`/技能` 與前綴 `&技能`（06 §3.3、§3.4，#280、#322）。

- 列表：Slash 指令回 ephemeral，分成內建的、自己建立的（含分享的審核狀態）和這個伺服器核准的；
  前綴指令回覆在頻道裡，只列內建的（自己建立的只有本人看得到）。
- 執行：和 `/問` 相同，只是 Agent 這回合一開始就載入指定的 Skill（`InboundMessage.skill`）。
  名稱不存在時由 Agent 回覆「沒有這個技能」，不送進模型。
- 建立、編輯：輸入框在 `skill_forms.py`；前綴指令開不了輸入框，請使用者改用 Slash 指令。
- 分享：把自己的送到目前的伺服器審核，管理員在 `/伺服器設定` 的「技能」頁處理（`skill_review.py`）。
"""

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.commands import ASK_OPTION_MAX, InboundHandler, ask_with_skill
from shield_ai.adapters.discord.inbound import attachment_ref
from shield_ai.adapters.discord.skill_forms import ManageView, SkillModal, manage_text
from shield_ai.control.flags import Flags
from shield_ai.skills import USER_SKILLS_FLAG, Skill, UserSkills
from shield_ai.skills.custom import MISSING
from shield_ai.storage.skill_shares import APPROVED, PENDING, REJECTED, Share
from shield_ai.storage.skills import StoredSkill

NO_SKILLS = "目前沒有可用的技能。"
RUN_WORDS = ("執行", "run")
RUN_USAGE = "用法：`&技能 執行 <技能名稱> <內容>`，例如 `&技能 執行 translate 把這段翻成英文：…`"

FORM_WORDS = ("建立", "create", "編輯", "edit")
FORM_ONLY_SLASH = "建立和編輯技能要用輸入框，請改用 `/技能 建立` 或 `/技能 編輯`。"
CLOSED = "目前不開放自己建立的技能。"
SHARE_NEEDS_GUILD = "請在要分享的伺服器裡使用 `/技能 分享`（輝盾要在那個伺服器裡）。"
STATUS_LABELS = {PENDING: "審核中", APPROVED: "已分享", REJECTED: "沒有核准或已下架"}
MAX_LIST_TEXT = 4000
"""一則訊息的文字元件最多幾個字。"""
MAX_CHOICES = 25
"""Discord 自動完成最多幾個選項。"""


def wants_form(text: str) -> bool:
    """`&技能 建立`、`&技能 編輯`。"""
    words = text.split(maxsplit=1)
    return bool(words) and words[0].casefold() in FORM_WORDS


def parse_run(text: str) -> tuple[str, str] | None:
    """`&技能` 後面的內容是 `執行 <名稱> <內容>` 時回傳（名稱, 內容）；不是執行時回傳 None。

    名稱或內容缺少時回傳的字串是空的，由呼叫端回覆用法。中間可以用換行或全形空白隔開；
    內容原樣保留（只去掉開頭的空白）。
    """
    head, name, content = (*text.split(None, 2), "", "", "")[:3]
    if head.casefold() not in RUN_WORDS:
        return None
    return name, content


def _own_line(skill: StoredSkill, statuses: Collection[str] = ()) -> str:
    escape = discord.utils.escape_markdown
    shown = "、".join(label for status, label in STATUS_LABELS.items() if status in statuses)
    return f"- **{escape(skill.name)}**：{escape(skill.description)}" + (
        f"（{shown}）" if shown else ""
    )


def _shared_section(shared: Sequence[Share], *, brief: bool) -> list[str]:
    if not shared:
        return []
    escape = discord.utils.escape_markdown
    if brief:
        return ["### 這個伺服器", "、".join(f"**{escape(s.name)}**" for s in shared)]
    lines = [f"- **{escape(s.name)}**：{escape(s.description)}" for s in shared]
    return ["### 這個伺服器", *lines]


def skills_text(
    skills: Sequence[Skill],
    mine: Sequence[StoredSkill] | None = None,
    shared: Sequence[Share] = (),
    statuses: Mapping[int, Collection[str]] | None = None,
) -> str:
    """`mine` 是自己建立的；None 時不提（公開的回覆，或功能關掉）。

    `shared` 是這個伺服器核准的，`statuses` 是自己的在這裡的審核狀態。
    全部列出超過一則訊息的上限時，伺服器的只列名稱。
    """
    text = _skills_text(skills, mine, shared, statuses or {}, brief=False)
    if len(text) > MAX_LIST_TEXT:
        text = _skills_text(skills, mine, shared, statuses or {}, brief=True)
    return text


def _skills_text(
    skills: Sequence[Skill],
    mine: Sequence[StoredSkill] | None,
    shared: Sequence[Share],
    statuses: Mapping[int, Collection[str]],
    *,
    brief: bool,
) -> str:
    if not skills and mine is None:
        return NO_SKILLS
    lines = [f"- **{s.name}**：{s.description}" for s in skills]
    if mine is not None:
        own = [_own_line(s, statuses.get(s.id, ())) for s in mine] or [
            "還沒有。用 `/技能 建立` 新增一個。"
        ]
        server = _shared_section(shared, brief=brief)
        lines = ["### 內建", *lines, "### 我的", *own, *server]
    return "\n".join(
        [
            "## 🧩 可用的技能",
            *lines,
            "",
            "-# 直接說出你要做的事，輝盾會自己判斷要套用哪個技能。",
        ]
    )


def make_skills_command(
    skills: Sequence[Skill],
    handle: InboundHandler | None = None,
    user_skills: UserSkills | None = None,
    flags: Flags | None = None,
) -> app_commands.Group:
    """`handle` 是 `/問` 用的同一個 handler；沒有給時沒有 `執行`。

    `user_skills` 是使用者自建的 Skill；沒有給時沒有 `建立`、`編輯`、`分享`。
    `flags` 關掉 `skills.user` 時，自己建立的與分享的都不列出，也不能建立、分享；
    仍然可以編輯與刪除已經有的。
    """

    async def owned(interaction: discord.Interaction[Any]) -> list[StoredSkill] | None:
        """按的人自己建立的；功能關掉時是 None。"""
        if user_skills is None or not await is_open(interaction):
            return None
        return await user_skills.owned(interaction.user.id)

    async def shared(interaction: discord.Interaction[Any]) -> list[Share]:
        """這個伺服器核准的；功能關掉或在私訊時是空的。"""
        if user_skills is None or interaction.guild_id is None or not await is_open(interaction):
            return []
        return await user_skills.approved(interaction.guild_id)

    async def is_open(interaction: discord.Interaction[Any]) -> bool:
        return flags is None or await flags.enabled(
            USER_SKILLS_FLAG,
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id,
            user_id=interaction.user.id,
        )

    group = app_commands.Group(
        name=locale_str("skill", zh_TW="技能"),
        description="Skill：輝盾做特定工作的步驟說明",
        allowed_installs=app_commands.AppInstallationType(guild=True, user=True),
        allowed_contexts=app_commands.AppCommandContext(
            guild=True, dm_channel=True, private_channel=True
        ),
    )

    @group.command(name=locale_str("list", zh_TW="列表"), description="列出可用的技能")
    async def list_(interaction: discord.Interaction[Any]) -> None:
        # 自己的加上內建的可能超過一般訊息的 2000 字：用上限 4000 字的文字元件
        view = ui.LayoutView(timeout=None)
        statuses = (
            await user_skills.share_statuses(interaction.user.id, interaction.guild_id)
            if user_skills is not None and interaction.guild_id is not None
            else None
        )
        text = skills_text(skills, await owned(interaction), await shared(interaction), statuses)
        view.add_item(ui.TextDisplay(text))
        await interaction.response.send_message(view=view, ephemeral=True)

    if user_skills is not None:
        _add_forms(group, user_skills, is_open)
    if handle is None:
        return group

    @group.command(name=locale_str("run", zh_TW="執行"), description="用指定的技能處理這件事")
    @app_commands.rename(
        name=locale_str("name", zh_TW="名稱"),
        content=locale_str("content", zh_TW="內容"),
        attachment=locale_str("attachment", zh_TW="附件"),
    )
    @app_commands.describe(
        name="要用的技能",
        content="要處理的內容；不填會開一個可以換行的輸入框",
        attachment="要一起交給 AI 讀的檔案（上限 8 MB）",
    )
    async def run(
        interaction: discord.Interaction[Any],
        name: str,
        content: app_commands.Range[str, 1, ASK_OPTION_MAX] | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        attachments = () if attachment is None else (attachment_ref(attachment),)
        await ask_with_skill(handle, interaction, name.strip(), content, attachments)

    @run.autocomplete("name")
    async def names(
        interaction: discord.Interaction[Any], current: str
    ) -> list[app_commands.Choice[str]]:
        # 每個人能用的不一樣，所以不是固定選單；自己建立的排前面
        mine = await owned(interaction) or []
        others = await shared(interaction)
        found = [s.name for s in mine] + [s.name for s in skills] + [s.name for s in others]
        return _choices(found, current)

    return group


def shared_text(name: str) -> str:
    return (
        f"📨 已送審技能「{discord.utils.escape_markdown(name.strip())}」。"
        "管理員會看到完整內容，核准後這個伺服器的人都能用。\n"
        "-# 管理員在 `/伺服器設定` 的「技能」頁審核；進度可以在 `/技能 列表` 查看。"
    )


def _choices(names: Sequence[str], current: str) -> list[app_commands.Choice[str]]:
    found = [n for n in dict.fromkeys(names) if current.strip().casefold() in n.casefold()]
    return [app_commands.Choice(name=n, value=n) for n in found[:MAX_CHOICES]]


def _add_forms(
    group: app_commands.Group,
    user_skills: UserSkills,
    is_open: Callable[[discord.Interaction[Any]], Awaitable[bool]],
) -> None:
    @group.command(
        name=locale_str("create", zh_TW="建立"), description="建立自己的技能（只有你能用）"
    )
    async def create(interaction: discord.Interaction[Any]) -> None:
        if not await is_open(interaction):
            await interaction.response.send_message(CLOSED, ephemeral=True)
            return
        await interaction.response.send_modal(SkillModal(user_skills))

    @group.command(name=locale_str("edit", zh_TW="編輯"), description="修改或刪除自己的技能")
    @app_commands.rename(name=locale_str("name", zh_TW="名稱"))
    @app_commands.describe(name="要修改或刪除的技能")
    async def edit(interaction: discord.Interaction[Any], name: str) -> None:
        owned = await user_skills.owned(interaction.user.id)
        skill = next((s for s in owned if s.name == name.strip()), None)
        if skill is None:
            await interaction.response.send_message(MISSING, ephemeral=True)
            return
        await interaction.response.send_message(
            manage_text(skill), view=ManageView(user_skills, skill), ephemeral=True
        )

    @group.command(
        name=locale_str("share", zh_TW="分享"),
        description="把自己的技能送給這個伺服器的管理員審核，核准後大家都能用",
    )
    @app_commands.rename(name=locale_str("name", zh_TW="名稱"))
    @app_commands.describe(name="要分享的技能")
    async def share(interaction: discord.Interaction[Any], name: str) -> None:
        if interaction.guild_id is None or not interaction.is_guild_integration():
            await interaction.response.send_message(SHARE_NEEDS_GUILD, ephemeral=True)
            return
        if not await is_open(interaction):
            await interaction.response.send_message(CLOSED, ephemeral=True)
            return
        owned = await user_skills.owned(interaction.user.id)
        skill = next((s for s in owned if s.name == name.strip()), None)
        problem = (
            MISSING
            if skill is None
            else await user_skills.share(interaction.user.id, skill.id, interaction.guild_id)
        )
        await interaction.response.send_message(problem or shared_text(name), ephemeral=True)

    @share.autocomplete("name")
    @edit.autocomplete("name")
    async def names(
        interaction: discord.Interaction[Any], current: str
    ) -> list[app_commands.Choice[str]]:
        return _choices([s.name for s in await user_skills.owned(interaction.user.id)], current)
