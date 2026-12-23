"""`/技能 建立`、`/技能 編輯` 的輸入框與按鈕（06 §3.4、#322）。

- 檢查、內容審查與儲存在 `skills/custom.py`；這裡只有 Discord 的部分。
- 畫面都是 ephemeral，讀寫一律用按的人自己的 id，不能操作別人的 Skill。
- 沒有儲存時（格式不對、審查沒過或無法使用）可以按「繼續編輯」，不用重打。
"""

from typing import Any

import discord
from discord import ui

from shield_ai.adapters.discord.ui import panel
from shield_ai.skills import SkillDraft, UserSkills
from shield_ai.skills.custom import (
    MAX_CUSTOM_BODY,
    MAX_CUSTOM_DESCRIPTION,
    MAX_CUSTOM_NAME,
    MISSING,
)
from shield_ai.storage.skills import StoredSkill

EMPTY_DRAFT = SkillDraft("", "", "")


def saved_text(name: str) -> str:
    return (
        f"✅ 已儲存技能「{discord.utils.escape_markdown(name)}」，只有你能用。\n"
        "-# 輝盾會在適合時自己套用，也可以用 `/技能 執行` 指定。\n"
        "-# 要給整個伺服器用，請用 `/技能 分享`；已經分享的，修改後要重新分享才會更新。"
    )


class SkillModal(ui.Modal):
    """建立（`skill_id` 是 None）或修改自己的 Skill。"""

    def __init__(
        self, skills: UserSkills, draft: SkillDraft = EMPTY_DRAFT, skill_id: int | None = None
    ) -> None:
        super().__init__(title="建立技能" if skill_id is None else "修改技能")
        self._skills, self._skill_id = skills, skill_id
        self.name: ui.TextInput[SkillModal] = ui.TextInput(
            label="名稱（不能有空白）",
            placeholder="週報整理",
            default=draft.name or None,
            max_length=MAX_CUSTOM_NAME,
        )
        self.description: ui.TextInput[SkillModal] = ui.TextInput(
            label="什麼時候使用（一行）",
            placeholder="整理週報、工作摘要時使用",
            default=draft.description or None,
            max_length=MAX_CUSTOM_DESCRIPTION,
        )
        self.body: ui.TextInput[SkillModal] = ui.TextInput(
            label="步驟內容",
            style=discord.TextStyle.paragraph,
            placeholder="1. 先問要整理的期間\n2. 依專案分段，每段列三個重點",
            default=draft.body or None,
            max_length=MAX_CUSTOM_BODY,
        )
        for item in (self.name, self.description, self.body):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # 審查鏈換備援時可能超過 Discord 的 3 秒回應期限：先回應
        await interaction.response.defer(ephemeral=True, thinking=True)
        draft = SkillDraft(self.name.value, self.description.value, self.body.value)
        problem = await self._skills.save(
            interaction.user.id,
            draft,
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id or 0,
            skill_id=self._skill_id,
        )
        if problem is None:
            await interaction.followup.send(saved_text(draft.name.strip()), ephemeral=True)
            return
        await interaction.followup.send(
            problem, view=RetryView(self._skills, draft, self._skill_id), ephemeral=True
        )


class RetryView(ui.View):
    """沒有儲存時把剛才打的內容帶回輸入框。"""

    def __init__(self, skills: UserSkills, draft: SkillDraft, skill_id: int | None) -> None:
        super().__init__(timeout=panel.TIMEOUT_S)
        self._skills, self._draft, self._skill_id = skills, draft, skill_id

    @ui.button(label="繼續編輯", emoji="✏️")
    async def retry(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        await interaction.response.send_modal(SkillModal(self._skills, self._draft, self._skill_id))


class ManageView(ui.View):
    """`/技能 編輯` 選了一個之後：修改或刪除。"""

    def __init__(self, skills: UserSkills, skill: StoredSkill) -> None:
        super().__init__(timeout=panel.TIMEOUT_S)
        self._skills, self.skill = skills, skill

    @ui.button(label="修改", emoji="✏️", style=discord.ButtonStyle.primary)
    async def edit(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        # 重新讀：這個畫面開著的時候可能已經改過
        owned = await self._skills.owned(interaction.user.id)
        current = next((s for s in owned if s.id == self.skill.id), None)
        if current is None:
            await interaction.response.edit_message(content=MISSING, view=None)
            return
        draft = SkillDraft(current.name, current.description, current.body)
        await interaction.response.send_modal(SkillModal(self._skills, draft, current.id))

    @ui.button(label="刪除", emoji="🗑")
    async def delete(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        name = discord.utils.escape_markdown(self.skill.name)
        await interaction.response.edit_message(
            content=f"確定要刪除技能「{name}」嗎？刪除後無法復原。\n"
            "如果有分享到伺服器，那裡的也會一起刪除，其他人不能再用。",
            view=DeleteView(self._skills, self.skill),
        )


class DeleteView(ui.View):
    def __init__(self, skills: UserSkills, skill: StoredSkill) -> None:
        super().__init__(timeout=panel.TIMEOUT_S)
        self._skills, self._skill = skills, skill

    @ui.button(label="確定刪除", emoji="🗑", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        deleted = await self._skills.delete(interaction.user.id, self._skill.id)
        name = discord.utils.escape_markdown(self._skill.name)
        await interaction.response.edit_message(
            content=f"🗑 已刪除技能「{name}」。" if deleted else MISSING, view=None
        )

    @ui.button(label="取消")
    async def cancel(self, interaction: discord.Interaction, _: ui.Button[Any]) -> None:
        await interaction.response.edit_message(
            content=manage_text(self._skill), view=ManageView(self._skills, self._skill)
        )


def manage_text(skill: StoredSkill) -> str:
    escape = discord.utils.escape_markdown
    return f"### 🧩 {escape(skill.name)}\n{escape(skill.description)}"
