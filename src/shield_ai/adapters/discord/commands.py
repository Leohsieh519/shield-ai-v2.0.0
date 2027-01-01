"""Slash 指令：`/問`、`/新對話`、`/無痕`，以及指令名稱的 `zh-TW` 在地化（11 §1、§1.6、§3.4）。

回答卡的「💬 接著問」也在這裡：效果和 `/問` 一樣，只是從那張卡片分支（11 §2.2）。

Slash 指令以英文名稱註冊，`locale_str` 的 `zh_TW` 參數是繁中介面顯示的名稱。
"""

import re
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Protocol

import discord
from discord import app_commands, ui
from discord.app_commands import locale_str

from shield_ai.adapters.discord.branch import FOLLOW, CardBranch, read_card
from shield_ai.adapters.discord.inbound import (
    PrefixLookup,
    attachment_ref,
    default_prefixes,
    scope_of,
    user_ref,
)
from shield_ai.adapters.discord.interaction_sink import InteractionSink, can_post, notice
from shield_ai.adapters.discord.quote import Quote
from shield_ai.adapters.discord.renderer import MessageSink
from shield_ai.adapters.discord.ui import ids, theme
from shield_ai.agent.inbound import AttachmentRef, InboundMessage, Scope
from shield_ai.assistants import UserAssistants
from shield_ai.assistants.custom import PLAIN


class InboundHandler(Protocol):
    """處理一則 `InboundMessage`。

    `anchor` 是回答卡要回覆的訊息 id（`/問` 的確認訊息）。`sink` 有值時卡片寫在那裡
    （bot 不能自己發訊息的地方，D6），沒有時由 bot 在頻道發卡片（D13）。
    `branch` 是要接續的回答卡（回覆卡片或按「💬 接著問」，11 §2.2）。
    `quote` 是被回覆的一般訊息（引用，11 §2.3）。
    """

    def __call__(
        self,
        inbound: InboundMessage,
        *,
        anchor: int | None = None,
        sink: MessageSink | None = None,
        branch: CardBranch | None = None,
        quote: Quote | None = None,
    ) -> Awaitable[None]: ...


class GuardedHandler(InboundHandler, Protocol):
    """有存取控制的 `InboundHandler`。"""

    async def refusal(self, inbound: InboundMessage) -> str | None:
        """不能使用的原因；可以使用時是 None。

        公開或只給本人看，由第一次回應 interaction 決定、之後不能改，所以要先問。"""
        ...


NewChatHandler = Callable[[int, Scope], Awaitable[None]]
"""`(user_id, scope)` → 結束這位使用者在這個地方的對話（`ConversationMemory.reset`）。"""

NEW_CHAT_REPLY = "🆕 已開始新對話，下一次提問不會帶入之前的內容。"

IncognitoToggle = Callable[[int], bool]
"""`user_id` → 切換無痕模式，回傳切換後是否開啟（`Incognito.toggle`）。"""

INCOGNITO_ON = (
    "🕶 已開啟無痕模式：這段期間不讀取、也不寫入記憶與對話歷史，結束後不會留下任何記憶。"
    "再用一次 `/無痕` 關閉。\n-# bot 重新啟動後會自動關閉；開啟期間卡片頁尾會顯示「🕶 無痕模式」。"
)
INCOGNITO_OFF = "已關閉無痕模式，之後的對話會照常使用記憶。"


def incognito_reply(on: bool) -> str:
    return INCOGNITO_ON if on else INCOGNITO_OFF


ASK_OPTION_MAX = 6000
"""Slash 字串參數的上限（Discord 規定）。"""
ASK_MODAL_MAX = 4000
"""Modal 多行輸入框的上限（Discord 規定）。"""
ASK_CONFIRMATION = "-# 💬 回答在下方 ↓"
"""`/問` 的公開確認訊息（11 §3.4）。

不顯示問題原文：Discord 已經在訊息上方顯示「某某 已使用 /問」，點開就看得到問題（#111）。
卡片仍然回覆這則訊息，所以頻道裡的人知道是哪一題的回答，也能回覆卡片接續（§2.2）。
"""


class ZhTwTranslator(app_commands.Translator):
    """把 `locale_str(..., zh_TW="…")` 的繁中名稱送給 Discord。"""

    async def translate(
        self,
        string: locale_str,
        locale: discord.Locale,
        context: app_commands.TranslationContextTypes,
    ) -> str | None:
        if locale is discord.Locale.taiwan_chinese:
            zh_tw: str | None = string.extras.get("zh_TW")
            return zh_tw
        return None


MAX_CHOICES = 25
"""Discord 自動完成最多幾個選項。"""


def name_choices(names: Iterable[str], current: str) -> list[app_commands.Choice[str]]:
    """自動完成：名稱裡有輸入的字。"""
    found = [n for n in dict.fromkeys(names) if current.strip().casefold() in n.casefold()]
    return [app_commands.Choice(name=n, value=n) for n in found[:MAX_CHOICES]]


def ask_scope(interaction: discord.Interaction) -> Scope:
    """在這裡提問時的 `Scope`；討論串和它的頻道分開算。"""
    # Slash 指令一定在某個頻道或私訊裡執行
    assert interaction.channel is not None
    # user-install 的指令也能在群組私訊、使用者之間的私訊用，那裡 guild_id 也是 None：
    # 只有 interaction 的 context 是 bot 私訊才算（10 §6.1 的 dm_only 記憶）。
    return scope_of(
        interaction.channel, interaction.guild_id, bot_dm=interaction.context.dm_channel
    )


def make_newchat_command(reset: NewChatHandler) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("newchat", zh_TW="新對話"), description="清空目前的對話，從頭開始"
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def newchat(interaction: discord.Interaction) -> None:
        await reset(interaction.user.id, ask_scope(interaction))
        await interaction.response.send_message(NEW_CHAT_REPLY, ephemeral=True)

    return newchat


def make_incognito_command(toggle: IncognitoToggle) -> app_commands.Command[Any, ..., None]:
    @app_commands.command(
        name=locale_str("incognito", zh_TW="無痕"), description="開關無痕模式：不讀也不寫記憶"
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def incognito(interaction: discord.Interaction) -> None:
        on = toggle(interaction.user.id)
        await interaction.response.send_message(incognito_reply(on), ephemeral=True)

    return incognito


async def _branch(
    interaction: discord.Interaction, card: discord.Message | None, prefixes: PrefixLookup
) -> CardBranch | None:
    if card is None:
        return None
    # 按鈕一定在 bot 的訊息上，這時 bot 已經登入
    assert interaction.client.user is not None
    # 卡片的問題是用這個伺服器的前綴問的（D10）
    return await read_card(card, interaction.client.user.id, await prefixes(interaction.guild_id))


async def _ask(
    handle: GuardedHandler,
    interaction: discord.Interaction,
    text: str,
    attachments: tuple[AttachmentRef, ...] = (),
    card: discord.Message | None = None,
    prefixes: PrefixLookup = default_prefixes,
    quote: Quote | None = None,
    skill: str | None = None,
    assistant: str | None = None,
) -> None:
    """`card` 是按了「💬 接著問」的那張回答卡；先回應 interaction（3 秒內）才讀卡片。

    `quote` 是右鍵「交給 Agent 處理」的那則訊息（#290）；`skill` 是 `/技能 執行` 指定的 Skill，
    `assistant` 是 `/問 助理:` 指定的自訂助理（#724）。
    """
    inbound = InboundMessage(
        platform="discord",
        user=user_ref(interaction.user),
        scope=ask_scope(interaction),
        text=text,
        attachments=attachments,
        skill=skill,
        assistant=assistant,
    )
    if (refusal := await handle.refusal(inbound)) is not None:
        await interaction.response.send_message(view=notice(refusal), ephemeral=True)
        return
    if not can_post(interaction):
        # bot 不能自己發訊息：卡片就是 interaction 的回覆，約 13 分鐘後轉私訊（D6）
        await interaction.response.defer(thinking=True)
        branch = await _branch(interaction, card, prefixes)
        await handle(inbound, sink=InteractionSink(interaction), branch=branch, quote=quote)
        return
    # 先回 interaction（3 秒內），卡片由 bot 自己發，之後的更新沒有 15 分鐘限制（D13）
    await interaction.response.send_message(ASK_CONFIRMATION)
    confirmation = await interaction.original_response()
    branch = await _branch(interaction, card, prefixes)
    await handle(inbound, anchor=confirmation.id, branch=branch, quote=quote)


HERE = ":here"
"""「助理」選單的預設值：照這裡的設定。助理的名稱不能有冒號，不會重複。"""


async def _assistant_choices(
    assistants: UserAssistants | None, interaction: discord.Interaction
) -> list[discord.SelectOption]:
    """`/問` 輸入框的「助理」選單（最多 15 個）；沒有開放時是空的。"""
    if assistants is None:
        return []
    user_id, scope = interaction.user.id, ask_scope(interaction)
    if not await assistants.enabled(user_id, scope):
        return []
    here = await assistants.chosen(user_id, scope)
    usual = PLAIN if here is None else f"{here.icon} {here.name}"
    return [
        discord.SelectOption(label=f"照這裡的設定（{usual}）", value=HERE, default=True),
        *(
            discord.SelectOption(label=f"{a.icon} {a.name}", value=a.name)
            for a in await assistants.available(user_id)
        ),
    ]


class AskModal(ui.Modal, title="問"):
    """`/問` 沒填內容時開的多行輸入框（Slash 參數不能換行，11 §1.5）。"""

    content: ui.TextInput["AskModal"] = ui.TextInput(
        label="內容", style=discord.TextStyle.paragraph, max_length=ASK_MODAL_MAX
    )

    def __init__(
        self,
        handle: GuardedHandler,
        attachments: tuple[AttachmentRef, ...] = (),
        skill: str | None = None,
        assistant: str | None = None,
        choices: list[discord.SelectOption] | None = None,
    ) -> None:
        """`choices` 是「助理」選單的選項；沒有就不顯示選單。"""
        super().__init__()
        self._handle = handle
        self._attachments = attachments
        self._skill = skill
        self._assistant = assistant
        self.assistants: ui.Select[AskModal] | None = None
        if choices:
            self.assistants = ui.Select(options=choices, custom_id="ask:assistant")
            self.add_item(ui.Label(text="助理", component=self.assistants))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        assistant = self._assistant
        if self.assistants is not None and (picked := self.assistants.values[0]) != HERE:
            assistant = picked
        await _ask(
            self._handle,
            interaction,
            self.content.value,
            self._attachments,
            skill=self._skill,
            assistant=assistant,
        )


async def ask_with_skill(
    handle: GuardedHandler,
    interaction: discord.Interaction,
    skill: str,
    content: str | None,
    attachments: tuple[AttachmentRef, ...] = (),
) -> None:
    """`/技能 執行`：和 `/問` 相同，只是這回合先載入指定的 Skill（#280）。"""
    if content is None or not content.strip():
        await interaction.response.send_modal(AskModal(handle, attachments, skill))
        return
    await _ask(handle, interaction, content, attachments, skill=skill)


def make_ask_command(
    handle: GuardedHandler, assistants: UserAssistants | None = None
) -> app_commands.Command[Any, ..., None]:
    """`assistants` 是「助理」欄位的自動完成與輸入框的選單；沒有給時不列出。"""

    @app_commands.command(
        name=locale_str("ask", zh_TW="問"), description="向輝盾 AI 提問或交辦事情"
    )
    # 使用者安裝的 App：bot 不在的伺服器、群組私訊也能用（D6）
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.rename(
        content=locale_str("content", zh_TW="內容"),
        attachment=locale_str("attachment", zh_TW="附件"),
        assistant=locale_str("assistant", zh_TW="助理"),
    )
    @app_commands.describe(
        content="想問的內容；不填會開一個可以換行的輸入框",
        attachment="要一起交給 AI 讀的檔案（文字檔等，上限 8 MB）",
        assistant="這一次用哪個助理回答；在 /設定 的「模型與助理」建立",
    )
    async def ask(
        interaction: discord.Interaction,
        content: app_commands.Range[str, 1, ASK_OPTION_MAX] | None = None,
        attachment: discord.Attachment | None = None,
        assistant: str | None = None,
    ) -> None:
        attachments = () if attachment is None else (attachment_ref(attachment),)
        if content is None or not content.strip():
            # 欄位已經選了助理就不再問一次
            choices = [] if assistant else await _assistant_choices(assistants, interaction)
            await interaction.response.send_modal(
                AskModal(handle, attachments, assistant=assistant, choices=choices)
            )
            return
        await _ask(handle, interaction, content, attachments, assistant=assistant)

    @ask.autocomplete("assistant")
    async def names(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if assistants is None:
            return []
        found = await assistants.names(interaction.user.id, ask_scope(interaction))
        return name_choices(found, current)

    return ask


class FollowModal(ui.Modal, title="接著問"):
    """「💬 接著問」開的輸入框，送出後從那張回答卡分支（11 §2.2）。"""

    content: ui.TextInput["FollowModal"] = ui.TextInput(
        label="內容", style=discord.TextStyle.paragraph, max_length=ASK_MODAL_MAX
    )

    def __init__(
        self, handle: GuardedHandler, card: discord.Message | None, prefixes: PrefixLookup
    ) -> None:
        super().__init__()
        self._handle = handle
        self._card = card
        self._prefixes = prefixes

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _ask(
            self._handle, interaction, self.content.value, card=self._card, prefixes=self._prefixes
        )


_FOLLOW_TEMPLATE = ids.PATTERN.replace("(?P<action>[^:]+)", re.escape(FOLLOW))


def make_follow_button(
    handle: GuardedHandler, prefixes: PrefixLookup = default_prefixes
) -> type[ui.DynamicItem[ui.Button[Any]]]:
    """回答卡「💬 接著問」的 handler：任何人都可以按，bot 重啟後也有效（07 §8）。"""

    class FollowButton(ui.DynamicItem[ui.Button[Any]], template=_FOLLOW_TEMPLATE):
        def __init__(self, custom_id: str) -> None:
            super().__init__(
                ui.Button(label=theme.FOLLOW_LABEL, emoji=theme.FOLLOW_EMOJI, custom_id=custom_id)
            )
            parsed = ids.decode(custom_id)
            # template 已保證格式正確
            assert parsed is not None
            self.parsed = parsed

        @classmethod
        async def from_custom_id(
            cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]
        ) -> "FollowButton":
            return cls(match.string)

        async def callback(self, interaction: discord.Interaction) -> None:
            if self.parsed.expired:
                await interaction.response.send_message(theme.EXPIRED_BUTTON, ephemeral=True)
                return
            await interaction.response.send_modal(
                FollowModal(handle, interaction.message, prefixes)
            )

    return FollowButton
