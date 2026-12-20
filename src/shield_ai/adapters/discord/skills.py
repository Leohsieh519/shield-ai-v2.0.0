"""`/技能 列表`、`/技能 執行` 與前綴 `&技能`（06 §3.3、#280）。

- 列表：Skill 不是私密內容，前綴指令直接回覆在頻道裡；Slash 指令回 ephemeral。
- 執行：和 `/問` 相同，只是 Agent 這回合一開始就載入指定的 Skill（`InboundMessage.skill`）。
  名稱不存在時由 Agent 回覆「沒有這個技能」，不送進模型。
- `建立`、`編輯`、`分享` 是 P3-11。
"""

from collections.abc import Sequence
from typing import Any

import discord
from discord import app_commands
from discord.app_commands import locale_str

from shield_ai.adapters.discord.commands import ASK_OPTION_MAX, InboundHandler, ask_with_skill
from shield_ai.adapters.discord.inbound import attachment_ref
from shield_ai.skills import Skill

NO_SKILLS = "目前沒有可用的技能。"
RUN_WORDS = ("執行", "run")
RUN_USAGE = "用法：`&技能 執行 <技能名稱> <內容>`，例如 `&技能 執行 translate 把這段翻成英文：…`"


def parse_run(text: str) -> tuple[str, str] | None:
    """`&技能` 後面的內容是 `執行 <名稱> <內容>` 時回傳（名稱, 內容）；不是執行時回傳 None。

    名稱或內容缺少時回傳的字串是空的，由呼叫端回覆用法。內容原樣保留（只去掉開頭的空白）。
    """
    head, _, rest = text.lstrip().partition(" ")
    if head.casefold() not in RUN_WORDS:
        return None
    name, _, content = rest.lstrip().partition(" ")
    return name.strip(), content.lstrip()


def skills_text(skills: Sequence[Skill]) -> str:
    if not skills:
        return NO_SKILLS
    lines = [f"- **{s.name}**：{s.description}" for s in skills]
    return "\n".join(
        [
            "## 🧩 可用的技能",
            *lines,
            "",
            "-# 直接說出你要做的事，輝盾會自己判斷要套用哪個技能。",
        ]
    )


def make_skills_command(
    skills: Sequence[Skill], handle: InboundHandler | None = None
) -> app_commands.Group:
    """`handle` 是 `/問` 用的同一個 handler；沒有給時只有 `列表`。"""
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
        await interaction.response.send_message(skills_text(skills), ephemeral=True)

    if handle is None or not skills:
        return group
    # Discord 的選項最多 25 個；內建 Skill 遠少於這個數字
    choices = [app_commands.Choice(name=s.name, value=s.name) for s in skills[:25]]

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
    @app_commands.choices(name=choices)
    async def run(
        interaction: discord.Interaction[Any],
        name: app_commands.Choice[str],
        content: app_commands.Range[str, 1, ASK_OPTION_MAX] | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        attachments = () if attachment is None else (attachment_ref(attachment),)
        await ask_with_skill(handle, interaction, name.value, content, attachments)

    return group
