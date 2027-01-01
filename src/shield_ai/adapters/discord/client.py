"""Discord Bot 本體：`/ping`、`/問`、`/新對話`、`/無痕`、`/模型`、`/記憶`、`/設定`、`/說明`、
`/伺服器設定`、`/admin`。

也把前綴指令與私訊轉成 `InboundMessage`。
"""

from collections.abc import Awaitable, Callable, Collection, Sequence
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from shield_ai.adapters.discord.approval import ApproveHandler, make_approve_button
from shield_ai.adapters.discord.ask import AskHandler, make_ask_items
from shield_ai.adapters.discord.assistants import make_assistants_command
from shield_ai.adapters.discord.assistants import make_open_button as make_assistants_button
from shield_ai.adapters.discord.branch import (
    CardBranch,
    card_reply_text,
    read_card,
    replied_card,
    resolved_card,
)
from shield_ai.adapters.discord.commands import (
    GuardedHandler,
    IncognitoToggle,
    NewChatHandler,
    ZhTwTranslator,
    make_ask_command,
    make_follow_button,
    make_incognito_command,
    make_newchat_command,
)
from shield_ai.adapters.discord.context_menu import make_context_menus
from shield_ai.adapters.discord.help import (
    Banners,
    make_help_button,
    make_help_command,
    make_help_opener,
)
from shield_ai.adapters.discord.inbound import PrefixLookup, default_prefixes, to_inbound
from shield_ai.adapters.discord.interactions import (
    SourcesLookup,
    StopHandler,
    SwitchHandler,
    make_sources_button,
    make_stop_button,
    make_switch_select,
)
from shield_ai.adapters.discord.memory import (
    UndoHandler,
    make_memory_command,
    make_open_button,
    make_undo_button,
)
from shield_ai.adapters.discord.mention import (
    HintLimiter,
    make_send_button,
    mention_text,
    send_hint,
)
from shield_ai.adapters.discord.moderation_alert import ModerationAlerts, make_alert_button
from shield_ai.adapters.discord.quote import REFUSED_QUOTE, Quote, fetch_quote
from shield_ai.adapters.discord.renewal import RenewHandler, make_renew_button
from shield_ai.adapters.discord.settings import (
    SettingsOpener,
    make_settings_command,
    make_settings_opener,
    make_setup_button,
)
from shield_ai.adapters.discord.settings import (
    make_open_button as make_settings_button,
)
from shield_ai.adapters.discord.sync import sync_if_changed
from shield_ai.adapters.discord.task import TaskHandler, make_task_button
from shield_ai.adapters.discord.tasks_panel import make_open_button as make_tasks_button
from shield_ai.adapters.discord.tasks_panel import make_tasks_command
from shield_ai.adapters.discord.ui.open_private import PanelOpener
from shield_ai.adapters.discord.welcome import DismissButton
from shield_ai.agent.inbound import InboundMessage
from shield_ai.assistants import UserAssistants
from shield_ai.memory.profile import LANGUAGES, ProfileStore, allows_quote

ReplyChannels = Callable[[int], Awaitable[Collection[int]]]
"""`guild_id` → 開放 @ 回覆的頻道（`ServerSettings.reply_channels`）。"""


async def no_reply_channels(guild_id: int) -> Collection[int]:
    return ()


MentionHint = Callable[[int], Awaitable[bool]]
"""`guild_id` → 沒開放的頻道 @bot 時是否顯示 D17 提示（`ServerSettings.mention_hint`）。"""


async def hint_on(guild_id: int) -> bool:
    return True


@app_commands.command(name="ping", description="確認 bot 是否在線")
async def ping(interaction: discord.Interaction) -> None:
    await interaction.response.send_message("pong")


LOCALE_LANGUAGES = {
    discord.Locale.taiwan_chinese: "繁體中文",
    discord.Locale.chinese: "简体中文",
    discord.Locale.american_english: "English",
    discord.Locale.british_english: "English",
    discord.Locale.japanese: "日本語",
}
"""沒設定 `/設定` 語言時，Discord 介面語言對應的翻譯目標；其他語言用 locale 代碼。"""


class ShieldBot(commands.Bot):
    def __init__(
        self,
        *,
        dev_guild_id: int | None,
        sync_state_path: Path,
        owner_ids: Collection[int] = (),
        on_inbound: GuardedHandler | None = None,
        on_new_chat: NewChatHandler | None = None,
        on_stop: StopHandler | None = None,
        on_switch: SwitchHandler | None = None,
        on_ask: AskHandler | None = None,
        admin: app_commands.Command[Any, ..., None] | None = None,
        model: app_commands.Command[Any, ..., None] | None = None,
        on_incognito: IncognitoToggle | None = None,
        on_undo: UndoHandler | None = None,
        on_sources: SourcesLookup | None = None,
        memory_panel: PanelOpener | None = None,
        tasks_panel: PanelOpener | None = None,
        assistants_panel: PanelOpener | None = None,
        assistants: UserAssistants | None = None,
        profiles: ProfileStore | None = None,
        settings: SettingsOpener | None = None,
        prefixes: PrefixLookup = default_prefixes,
        banners: Banners | None = None,
        server: app_commands.Command[Any, ..., None] | None = None,
        skills: app_commands.Group | None = None,
        reply_channels: ReplyChannels = no_reply_channels,
        mention_hint: MentionHint = hint_on,
        on_task: TaskHandler | None = None,
        on_approve: ApproveHandler | None = None,
        on_renew: RenewHandler | None = None,
        alerts: ModerationAlerts | None = None,
        on_start: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """`admin` 是全域指令（D19，2026-12-12 修改）：誰都看得到，不是 Developer
        的人用了會收到拒絕訊息。

        `owner_ids` 是 `OWNER_IDS`（02 §1），`is_owner()` 依它判斷；
        空的時候 discord.py 改看 Discord App 的擁有者或 Team 成員。

        `model` 是 `/模型`（全域指令，和 `/問` 一樣只在啟用 Agent 時註冊）。
        `on_undo` 是回答卡「🧠 已記住」旁的「↩️ 復原」（`MemoryStore.undo`）。
        `memory_panel` 開 `/記憶` 面板（Slash 指令與 `&記憶` 的「🔒 開啟」按鈕共用）。
        `tasks_panel` 開 `/任務` 面板（Slash 指令與 `&任務` 的「🔒 開啟」按鈕共用，#290）。
        `assistants_panel` 開 `/助理` 面板（Slash 指令與 `&助理` 的按鈕共用，#724）；
        `assistants` 是 `/問` 的「助理」欄位列出的。
        `profiles` 是 `/設定`、`&設定` 的「🔒 開啟」與引導區塊的「⚙️ 快速設定」讀寫的設定；
        `settings` 開 `/設定` 面板（沒有給的話只用 `profiles` 組一個沒有審查與外部按鈕的）。
        `banners` 是 `/說明` 顯示的試用活動公告（#318）。
        `prefixes` 是伺服器可用的前綴（自訂前綴，D10）；`server` 是 `/伺服器設定`。
        `skills` 是 `/技能`（和 `/問` 一樣只在啟用 Agent 時註冊，#280）。
        `reply_channels` 是開放 @ 回覆的頻道（11 §1.4）；`mention_hint` 是其他頻道要不要提示。
        `on_task` 是暫停卡片的「▶ 繼續」「⏹ 停止」；`on_start` 在登入後、連上 gateway 前
        呼叫一次（把上次執行中的任務改成暫停，#255）。`on_approve` 是核准區塊的三顆按鈕（#269）。
        `on_renew` 是排程續期通知的「再續 30 天」（#586）。`alerts` 是私訊創造者的審核按鈕（#598）。
        """
        # 記憶體設定見 docs/09-deployment.md §3.1。
        # message_content 是特權 intent（前綴指令要讀訊息內容），要先在 Developer Portal 打開。
        intents = discord.Intents.default()
        intents.members = False
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            owner_ids=set(owner_ids),
            max_messages=200,
            member_cache_flags=discord.MemberCacheFlags.none(),
            chunk_guilds_at_startup=False,
            # 模型輸出可能被 prompt injection 塞進 @everyone / <@id>：預設一律不通知任何人，
            # 真的需要 @ 人的訊息再個別允許。
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self._dev_guild_id = dev_guild_id
        self._sync_state_path = sync_state_path
        self._on_inbound = on_inbound
        self._on_new_chat = on_new_chat
        self._on_stop = on_stop
        self._on_switch = on_switch
        self._on_ask = on_ask
        self._admin = admin
        self._model = model
        self._skills = skills
        self._on_incognito = on_incognito
        self._on_undo = on_undo
        self._on_sources = on_sources
        self._memory_panel = memory_panel
        self._tasks_panel = tasks_panel
        self._assistants_panel = assistants_panel
        self._assistants = assistants
        self._profiles = profiles
        self._settings = settings
        self._prefixes = prefixes
        self._banners = banners
        self._server = server
        self._reply_channels = reply_channels
        self._mention_hint = mention_hint
        self._on_task = on_task
        self._on_approve = on_approve
        self._on_renew = on_renew
        self._alerts = alerts
        self._on_start = on_start
        self._hints = HintLimiter()

    async def setup_hook(self) -> None:
        await self.tree.set_translator(ZhTwTranslator())
        self.tree.add_command(ping)
        # 沒有啟用 Agent（沒有模型金鑰）時不會回答、也沒有對話可以結束，不註冊
        if self._on_inbound is not None:
            self.tree.add_command(make_ask_command(self._on_inbound, self._assistants))
            # 右鍵選單：摘要、翻譯、交給 Agent 處理（#290）
            for menu in make_context_menus(self._on_inbound, self._refuses, self._language_of):
                self.tree.add_command(menu)
            self.add_dynamic_items(make_follow_button(self._on_inbound, self._prefixes))
            self.add_dynamic_items(
                make_send_button(self._ask_message, lambda: self.user.id if self.user else None)
            )
            # 說明只在有 Agent 時註冊：沒有 Agent 時說明裡的指令都不能用
            open_help = make_help_opener(self._prefixes, self._banners)
            self.tree.add_command(make_help_command(open_help))
            self.add_dynamic_items(make_help_button(open_help), DismissButton)
        if self._on_new_chat is not None:
            self.tree.add_command(make_newchat_command(self._on_new_chat))
        if self._on_incognito is not None:
            self.tree.add_command(make_incognito_command(self._on_incognito))
        if self._on_stop is not None:
            self.add_dynamic_items(make_stop_button(self._on_stop))
        if self._on_switch is not None:
            self.add_dynamic_items(make_switch_select(self._on_switch))
        if self._on_task is not None:
            self.add_dynamic_items(make_task_button(self._on_task))
        if self._on_approve is not None:
            self.add_dynamic_items(make_approve_button(self._on_approve))
        if self._on_renew is not None:
            self.add_dynamic_items(make_renew_button(self._on_renew))
        if self._alerts is not None:
            self.add_dynamic_items(make_alert_button(self._alerts))
        if self._on_undo is not None:
            self.add_dynamic_items(make_undo_button(self._on_undo))
        if self._on_sources is not None:
            self.add_dynamic_items(make_sources_button(self._on_sources))
        if self._memory_panel is not None:
            self.tree.add_command(make_memory_command(self._memory_panel))
            self.add_dynamic_items(make_open_button(self._memory_panel))
        if self._tasks_panel is not None:
            self.tree.add_command(make_tasks_command(self._tasks_panel))
            self.add_dynamic_items(make_tasks_button(self._tasks_panel))
        if self._assistants_panel is not None:
            self.tree.add_command(make_assistants_command(self._assistants_panel))
            self.add_dynamic_items(make_assistants_button(self._assistants_panel))
        if self._profiles is not None:
            open_settings = self._settings or make_settings_opener(self._profiles)
            self.tree.add_command(make_settings_command(open_settings))
            self.add_dynamic_items(
                make_settings_button(open_settings), make_setup_button(self._profiles)
            )
        if self._on_ask is not None:
            self.add_dynamic_items(*make_ask_items(self._on_ask))
        if self._model is not None:
            self.tree.add_command(self._model)
        if self._skills is not None:
            self.tree.add_command(self._skills)
        if self._server is not None:
            self.tree.add_command(self._server)
        if self._admin is not None:
            self.tree.add_command(self._admin)
        await sync_if_changed(self.tree, self._dev_guild_id, self._sync_state_path)
        # setup_hook 只在啟動時跑一次（重新連線不會）：on_ready 會重複觸發，不能放那裡
        if self._on_start is not None:
            await self._on_start()

    async def on_message(self, message: discord.Message) -> None:
        # 不呼叫 process_commands：前綴指令由我們自己的解析器處理（D15）。
        if self._on_inbound is None:
            return
        if message.author.bot:
            return
        prefixes = await self._prefixes(message.guild.id if message.guild else None)
        inbound = await to_inbound(message, prefixes)
        branch: CardBranch | None = None
        if inbound is None and (card_reply := await self._card_reply(message, prefixes)):
            inbound, branch = card_reply
        if inbound is None:
            inbound = await self._mention(message, prefixes)
        if inbound is None:
            return
        await self._answer(message, inbound, prefixes, branch)

    async def _answer(
        self,
        message: discord.Message,
        inbound: InboundMessage,
        prefixes: Sequence[str],
        branch: CardBranch | None = None,
    ) -> None:
        """帶入 `message` 回覆的回答卡或一般訊息，再交給 `on_inbound`。"""
        assert self._on_inbound is not None  # 呼叫端已經確認
        # 回覆 bot 的回答卡：從那張卡片分支（11 §2.2）
        if branch is None and inbound.reply_to is not None and self.user is not None:
            branch = await replied_card(message, self.user.id, prefixes)
        # 回覆其他訊息：引用那則訊息（11 §2.3、D16）
        quote = await fetch_quote(message) if branch is None else None
        if quote is not None and await self._refuses(quote, message.author.id):
            quote = REFUSED_QUOTE
        # 回答卡回覆使用者這則訊息並提及，頻道熱鬧時才看得出在回答誰（#113）
        await self._on_inbound(inbound, anchor=message.id, branch=branch, quote=quote)

    async def _language_of(self, user_id: int, locale: discord.Locale) -> str:
        """翻譯的目標語言：`/設定` 的語言，沒設定時用 Discord 介面語言（#290）。"""
        language = (await self._profiles.get(user_id)).language if self._profiles else None
        return LANGUAGES.get(language or "", "") or LOCALE_LANGUAGES.get(locale, str(locale))

    async def _refuses(self, quote: Quote, asker_id: int) -> bool:
        """被回覆的人在 `/設定` 關掉「可以被引用」（11 §2.3 第 6 點）；引用自己的不受影響。"""
        if self._profiles is None or quote.author_id is None or quote.author_id == asker_id:
            return False
        return not allows_quote(await self._profiles.get(quote.author_id))

    async def _card_reply(
        self, message: discord.Message, prefixes: Sequence[str]
    ) -> tuple[InboundMessage, CardBranch] | None:
        """伺服器裡回覆 bot 的回答卡、沒加前綴：當成 `問`，從那張卡片接續（11 §2.2、#304）。

        所有頻道都算（回覆卡片本身就是在跟 bot 說話），不看有沒有開 @ 提及。
        回覆 bot 的其他訊息（提示、錯誤）、只有表情符號或貼圖時不觸發。私訊本來就不用前綴。
        """
        if message.guild is None or self.user is None:
            return None
        card = resolved_card(message, self.user.id)
        if card is None:
            return None
        text = card_reply_text(message.content, self.user.id)
        if text is None:
            return None
        branch = await read_card(card, self.user.id, prefixes)
        if branch is None:
            return None
        inbound = await to_inbound(message, prefixes, ask_text=text)
        return None if inbound is None else (inbound, branch)

    async def _mention(
        self, message: discord.Message, prefixes: Sequence[str]
    ) -> InboundMessage | None:
        """`@bot 內容`：開放的頻道當成 `問`；沒開放的頻道顯示 D17 提示（11 §1.4）。"""
        if message.guild is None or self.user is None:
            return None
        text = mention_text(message.content, self.user.id)
        if text is None:
            return None
        channel = message.channel
        opened = await self._reply_channels(message.guild.id)
        if channel.id in opened or getattr(channel, "parent_id", None) in opened:
            return await to_inbound(message, prefixes, ask_text=text)
        # 伺服器關掉提示時不回應，和 bot 不能發言的頻道一樣（11 §1.2）
        if await self._mention_hint(message.guild.id):
            await send_hint(message, prefixes[0], self._hints)
        return None

    async def _ask_message(self, message: discord.Message, text: str) -> None:
        """D17 提示的「📨 直接送出」：把原訊息當成 `&問` 處理。"""
        inbound = await to_inbound(message, ask_text=text)
        if inbound is not None and self._on_inbound is not None:
            prefixes = await self._prefixes(message.guild.id if message.guild else None)
            await self._answer(message, inbound, prefixes)
