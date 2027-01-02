"""組裝並執行 bot；收到 SIGTERM 時正常關閉。"""

import asyncio
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path

import discord
import structlog

from shield_ai.adapters.discord.admin import Home, make_admin_command
from shield_ai.adapters.discord.assistants import AssistantsEntry
from shield_ai.adapters.discord.client import ShieldBot
from shield_ai.adapters.discord.features import ApprovalOverrides
from shield_ai.adapters.discord.help import make_banners
from shield_ai.adapters.discord.memory import make_check, make_panel_opener, make_used_opener
from shield_ai.adapters.discord.model_command import make_model_command, make_model_opener
from shield_ai.adapters.discord.moderation_alert import ModerationAlerts
from shield_ai.adapters.discord.server import ServerSettings, make_server_command
from shield_ai.adapters.discord.server_info import InfoPage
from shield_ai.adapters.discord.server_persona import PersonaPage
from shield_ai.adapters.discord.settings import make_screen, make_settings_opener
from shield_ai.adapters.discord.skills import make_skills_command
from shield_ai.adapters.discord.tasks_panel import make_panel_opener as make_tasks_opener
from shield_ai.app import tailnet
from shield_ai.app.approvals import Approvers, PendingApprovals
from shield_ai.app.auto_run import AutoRun
from shield_ai.app.backup import daily_backup, seconds_until_next
from shield_ai.app.container import AgentServices, agent_services, quota_defaults
from shield_ai.app.handler import (
    ButtonAccess,
    GuardedInbound,
    PendingQuestions,
    RunningAnswers,
    make_inbound_handler,
)
from shield_ai.app.notify import Notifier
from shield_ai.app.settings import Settings
from shield_ai.app.tasks import PausedTasks
from shield_ai.control.moderation import ViolationRecorder
from shield_ai.memory.profile import RETENTION_DAYS, ProfileStore, keeps_history
from shield_ai.memory.store import MemoryStore
from shield_ai.scheduler import REMIND, RUN, WATCH, Scheduler, TaskManager
from shield_ai.scheduler.watch import Watcher
from shield_ai.storage.conversations import ConversationRepo
from shield_ai.storage.db import reclaim_space
from shield_ai.storage.sources import SourceRepo

log = structlog.get_logger(__name__)

# 和 DB 一樣放在 data/（.gitignore 已排除，git pull 不會動到）
SYNC_STATE_PATH = Path("data/command_sync.sha256")

# 每天台灣時間 04:30（UTC 20:30）清理，避開 04:00 的備份
CLEANUP_HOUR_UTC = 20
CLEANUP_MINUTE = 30


async def run(settings: Settings) -> None:
    async with agent_services(settings) as services:
        await _run_bot(settings, services)
    log.info("已關閉")


async def daily_cleanup(
    violations: ViolationRecorder,
    conversations: ConversationRepo,
    profiles: ProfileStore,
    sources: SourceRepo,
    memories: MemoryStore,
    database_url: str,
) -> None:
    """背景任務：每天清空超過保留期限的審查原文片段、對話與過期的記憶，再回收 DB 空間（09 §4）。

    不依賴 `backup_enabled`；失敗只記錄，各自獨立。
    """
    while True:
        now = datetime.now(UTC)
        await asyncio.sleep(seconds_until_next(now, CLEANUP_HOUR_UTC, CLEANUP_MINUTE))
        try:
            cleared = await violations.clean_up()
            log.info("moderation_excerpts_cleared", count=cleared)
        except Exception:
            log.exception("審查原文片段清理失敗")
        try:
            purged = await conversations.purge(
                datetime.now(UTC), days=RETENTION_DAYS, shorter=await profiles.retention()
            )
            log.info("conversations_purged", count=purged)
        except Exception:
            log.exception("對話清理失敗")
        try:
            purged = await sources.purge(
                datetime.now(UTC), days=RETENTION_DAYS, shorter=await profiles.retention()
            )
            log.info("answer_sources_purged", count=purged)
        except Exception:
            log.exception("回答來源清理失敗")
        try:
            log.info("memories_purged", count=await memories.purge())
        except Exception:
            log.exception("記憶清理失敗")
        try:
            await reclaim_space(database_url)
        except Exception:
            log.exception("回收 DB 空間失敗")


async def _run_bot(settings: Settings, services: AgentServices) -> None:
    # handler 透過 bot 找頻道，bot 又要在建立時拿到 handler：用 closure 延後取用 bot。
    running = RunningAnswers(services.agent)
    servers = ServerSettings(services.guilds)
    overrides = ApprovalOverrides(services.flags, services.flag_repo)
    memory_check = make_check(
        services.profiles,
        services.incognito,
        make_screen(services.moderator, services.violations, "記憶"),
    )

    def info_page(guild_id: int) -> InfoPage:
        screen = make_screen(services.moderator, services.violations, "伺服器資料")
        return InfoPage(services.guild_info, screen, services.flags, guild_id)

    def persona_page() -> PersonaPage:
        screen = make_screen(services.moderator, services.violations, "伺服器人設")
        return PersonaPage(screen, services.flags)

    memory_panel = make_panel_opener(services.store, services.episodes, memory_check)

    async def dm(user_id: int) -> discord.abc.Messageable:
        return await (await bot.fetch_user(user_id)).create_dm()

    notifier = Notifier(
        services.profiles, lambda channel_id: bot.get_partial_messageable(channel_id), dm
    )

    async def first_time(user_id: int) -> bool:
        # 選「不保存」或對話被清理掉的人不會有對話紀錄：存過設定就不算第一次
        return await services.memory.first_time(user_id) and not await services.profiles.exists(
            user_id
        )

    async def keeps(user_id: int, guild_id: int | None) -> bool:
        return keeps_history(await services.profiles.get(user_id, guild_id))

    open_settings = make_settings_opener(
        services.profiles,
        screen=make_screen(services.moderator, services.violations),
        models=make_model_opener(services.catalog, services.billing),
        memory=memory_panel,
        flags=services.flags,
        overrides=overrides,
        data=services.user_data,
        incognito=services.incognito,
        stop_tasks=lambda user_id: tasks.stop_running(user_id),
        reasoning=services.agent.reasoning,
        assistants=AssistantsEntry(services.assistants, services.catalog, services.billing),
    )
    home = Home(
        services.access,
        services.quota,
        services.status,
        services.moderation,
        services.flags,
        services.flag_repo,
        services.quota_repo,
        quota_defaults(settings),
        services.fail_open,
        services.debug_mode,
        services.billing,
        services.review_chain,
        services.image_review_chain,
        services.violations,
        services.search_default,
        services.search_sites,
        services.user_skills,
    )
    alerts = None
    if (creator_id := settings.creator_id) is not None:

        async def tell_creator(view: discord.ui.LayoutView) -> discord.Message | None:
            sent = await notifier.dm(creator_id, view=view)
            if isinstance(sent, discord.Message):
                return sent
            log.warning("審查通知沒有送到創造者", result=str(sent))
            return None

        alerts = ModerationAlerts(home, creator_id, tell_creator)
        services.violations.on_pending = alerts.schedule
    handler = make_inbound_handler(
        services.agent,
        services.memory.reset,
        lambda channel_id: bot.get_partial_messageable(channel_id),
        running,
        services.inputs,
        incognito=services.incognito,
        fork=services.memory.branch,
        keeps=keeps,
        last_answer=services.memory.last_answer,
        writes=services.writes,
        learner=services.learner,
        first_time=first_time,
        prefixes=servers.prefixes,
        notifier=notifier,
        sessions=services.sessions,
        skills=services.skills,
        assistants=services.assistants,
    )
    button_access = ButtonAccess(services.access)
    tasks = PausedTasks(
        services.agent,
        services.sessions,
        running,
        lambda channel_id: bot.get_partial_messageable(channel_id),
        services.writes,
        notifier,
        services.inputs,
        button_access,
    )
    guarded = GuardedInbound(
        services.access, handler, lambda channel_id: bot.get_partial_messageable(channel_id)
    )
    auto_run = AutoRun(services.agent, running, services.sessions, services.writes, notifier)
    watcher = Watcher(
        services.scheduled_tasks,
        services.read_source,
        services.judge,
        services.moderator,
        services.quota.budget_left,
        notifier.notice,
        services.profiles,
    )
    scheduler = Scheduler(
        services.scheduled_tasks,
        services.access,
        services.flags,
        {
            REMIND: lambda t, late: notifier.remind(t.user_id, t.prompt, late),
            RUN: lambda t, late: auto_run.run(t.user_id, t.prompt, late),
            WATCH: lambda t, late: watcher.check(t),
        },
        notifier.notice,
        notifier.ask_renewal,
        services.quota.task_limit,
    )
    logged_in = asyncio.Event()

    async def on_start() -> None:
        await tasks.restore()
        logged_in.set()

    async def run_scheduler() -> None:
        await logged_in.wait()  # 登入後才能傳私訊
        await scheduler.run()

    bot = ShieldBot(
        dev_guild_id=settings.dev_guild_id,
        sync_state_path=SYNC_STATE_PATH,
        owner_ids=settings.owner_ids,
        on_inbound=guarded,
        on_new_chat=services.memory.reset,
        on_stop=running.stop,
        on_switch=services.agent.switch_model,
        on_ask=PendingQuestions(
            services.agent,
            services.sessions,
            running,
            services.writes,
            notifier,
            services.inputs,
            button_access,
        ),
        admin=make_admin_command(
            services.catalog,
            services.discover,
            home,
        ),
        model=make_model_command(services.catalog, services.billing),
        on_incognito=services.incognito.toggle,
        on_undo=services.store.undo,
        on_sources=services.answer_sources.get,
        on_memories=make_used_opener(services.store, services.episodes, memory_check),
        memory_panel=memory_panel,
        tasks_panel=make_tasks_opener(
            tasks.listed,
            tasks.stop_listed,
            TaskManager(services.scheduled_tasks, services.flags, services.booking),
            make_screen(services.moderator, services.violations, "任務內容"),
        ),
        assistants=services.assistants,
        profiles=services.profiles,
        settings=open_settings,
        prefixes=servers.prefixes,
        banners=make_banners(services.billing),
        server=make_server_command(
            servers, overrides, services.user_skills, info_page, persona_page
        ),
        skills=make_skills_command(services.skills, guarded, services.user_skills, services.flags),
        reply_channels=servers.reply_channels,
        mention_hint=servers.mention_hint,
        on_task=tasks.press,
        on_renew=scheduler.renew,
        alerts=alerts,
        on_approve=PendingApprovals(
            services.agent,
            services.sessions,
            running,
            services.writes,
            Approvers(servers, services.access.role),
            notifier,
            services.inputs,
            button_access,
        ).press,
        on_start=on_start,
    )

    services.directory.client = bot

    # Pterodactyl 重啟 / 停止時送 SIGTERM。Windows 不支援 add_signal_handler，
    # 開發時用 Ctrl+C（KeyboardInterrupt）結束。
    if sys.platform != "win32":
        loop = asyncio.get_running_loop()
        closing: set[asyncio.Task[None]] = set()

        def _on_sigterm() -> None:
            log.info("收到 SIGTERM，正在關閉")
            task = loop.create_task(bot.close())
            closing.add(task)
            task.add_done_callback(closing.discard)

        loop.add_signal_handler(signal.SIGTERM, _on_sigterm)

    backup = asyncio.create_task(daily_backup(settings)) if settings.backup_enabled else None
    cleanup = asyncio.create_task(
        daily_cleanup(
            services.violations,
            services.conversations,
            services.profiles,
            services.answer_sources,
            services.store,
            settings.database_url,
        )
    )
    scheduled = asyncio.create_task(run_scheduler())
    network = asyncio.create_task(tailnet.keep_connected()) if settings.tailscale_enabled else None
    try:
        async with bot:
            await bot.start(settings.discord_token.get_secret_value())
    finally:
        scheduled.cancel()
        cleanup.cancel()
        if backup is not None:
            backup.cancel()
        if network is not None:
            network.cancel()
            await asyncio.wait([network])  # 等 tailscaled 停下來
