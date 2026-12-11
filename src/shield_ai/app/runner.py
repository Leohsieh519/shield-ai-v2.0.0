"""組裝並執行 bot；收到 SIGTERM 時正常關閉。"""

import asyncio
import signal
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog

from shield_ai.adapters.discord.admin import Home, make_admin_command
from shield_ai.adapters.discord.client import ShieldBot
from shield_ai.adapters.discord.memory import make_panel_opener
from shield_ai.adapters.discord.model_command import make_model_command, make_model_opener
from shield_ai.adapters.discord.server import ServerSettings, make_server_command
from shield_ai.adapters.discord.settings import make_screen, make_settings_opener
from shield_ai.app.backup import daily_backup, seconds_until_next
from shield_ai.app.container import AgentServices, agent_services
from shield_ai.app.handler import (
    PendingQuestions,
    RunningAnswers,
    guard_inbound,
    make_inbound_handler,
)
from shield_ai.app.settings import Settings
from shield_ai.memory.profile import MAX_RETENTION_DAYS, ProfileStore, retention_days
from shield_ai.storage.userdata import UserDataRepo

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


async def prune_conversations(profiles: ProfileStore, userdata: UserDataRepo, now: datetime) -> int:
    """刪掉超過保留天數的對話內容：系統上限套用到所有人，選了更短的人再照自己的天數刪。"""
    count = await userdata.prune_messages(now - timedelta(days=MAX_RETENTION_DAYS))
    shorter: dict[int, list[int]] = {}
    for user_id, profile in (await profiles.with_privacy()).items():
        days = retention_days(profile)
        if days < MAX_RETENTION_DAYS:
            shorter.setdefault(days, []).append(user_id)
    for days, user_ids in shorter.items():
        count += await userdata.prune_messages(now - timedelta(days=days), user_ids)
    return count


async def daily_cleanup(services: AgentServices) -> None:
    """背景任務：每天清空過期的審查原文片段與對話內容。不依賴 `backup_enabled`；失敗只記錄。"""
    while True:
        now = datetime.now(UTC)
        await asyncio.sleep(seconds_until_next(now, CLEANUP_HOUR_UTC, CLEANUP_MINUTE))
        try:
            cleared = await services.violations.clean_up()
            log.info("moderation_excerpts_cleared", count=cleared)
        except Exception:
            log.exception("審查原文片段清理失敗")
        try:
            pruned = await prune_conversations(
                services.profiles, services.userdata, datetime.now(UTC)
            )
            log.info("conversation_messages_pruned", count=pruned)
        except Exception:
            log.exception("對話保留天數清理失敗")


async def _run_bot(settings: Settings, services: AgentServices) -> None:
    # handler 透過 bot 找頻道，bot 又要在建立時拿到 handler：用 closure 延後取用 bot。
    running = RunningAnswers(services.agent)
    servers = ServerSettings(services.guilds)
    memory_panel = make_panel_opener(services.store)
    open_settings = make_settings_opener(
        services.profiles,
        screen=make_screen(services.moderator),
        models=make_model_opener(services.catalog, services.quota.turns_today),
        memory=memory_panel,
        flags=services.flags,
        userdata=services.userdata,
        incognito=services.incognito,
    )
    handler = make_inbound_handler(
        services.agent,
        services.memory.reset,
        lambda channel_id: bot.get_partial_messageable(channel_id),
        running,
        services.inputs,
        incognito=services.incognito,
        fork=services.memory.branch,
        writes=services.writes,
        learner=services.learner,
        first_time=services.memory.first_time,
        prefixes=servers.prefixes,
    )
    handler = guard_inbound(
        services.access, handler, lambda channel_id: bot.get_partial_messageable(channel_id)
    )
    bot = ShieldBot(
        dev_guild_id=settings.dev_guild_id,
        sync_state_path=SYNC_STATE_PATH,
        owner_ids=settings.owner_ids,
        on_inbound=handler,
        on_new_chat=services.memory.reset,
        on_stop=running.stop,
        on_ask=PendingQuestions(services.agent, services.sessions, running, services.writes),
        admin=make_admin_command(
            services.catalog,
            services.discover,
            Home(services.access, services.quota, services.status),
        ),
        model=make_model_command(services.catalog, services.quota.turns_today),
        on_incognito=services.incognito.toggle,
        on_undo=services.store.undo,
        memory_panel=memory_panel,
        profiles=services.profiles,
        settings=open_settings,
        prefixes=servers.prefixes,
        server=make_server_command(servers),
        reply_channels=servers.reply_channels,
    )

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
    cleanup = asyncio.create_task(daily_cleanup(services))
    try:
        async with bot:
            await bot.start(settings.discord_token.get_secret_value())
    finally:
        cleanup.cancel()
        if backup is not None:
            backup.cancel()
