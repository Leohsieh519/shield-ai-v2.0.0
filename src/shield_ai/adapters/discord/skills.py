"""`/技能 列表`、`&技能`：列出可用的 Skill（06 §3.3、#280）。

Skill 不是私密內容，前綴指令直接回覆在頻道裡；Slash 指令回 ephemeral。
`/技能 執行` 要讓 Agent 在這回合先載入指定的 Skill，另外處理；`建立`、`編輯`、`分享` 是 P3-11。
"""

from collections.abc import Sequence
from typing import Any

import discord
from discord import app_commands
from discord.app_commands import locale_str

from shield_ai.skills import Skill

NO_SKILLS = "目前沒有可用的技能。"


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


def make_skills_command(skills: Sequence[Skill]) -> app_commands.Group:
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

    return group
