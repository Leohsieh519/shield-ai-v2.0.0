"""Main entry point — commands.Bot with cogs and services."""

import os
import sys
import logging
import asyncio
from datetime import datetime, timezone, timedelta
from pathlib import Path

import discord
from discord.ext import commands
import yaml
from dotenv import load_dotenv

load_dotenv()

TZ_TAIPEI = timezone(timedelta(hours=8))

class TaipeiFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=TZ_TAIPEI)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime(self.default_time_format)

_handler = logging.StreamHandler(sys.stdout)
_fhandler = logging.FileHandler("bot.log", encoding="utf-8")
for h in (_handler, _fhandler):
    h.setFormatter(TaipeiFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))

logging.basicConfig(level=logging.INFO, handlers=[_handler, _fhandler])
logger = logging.getLogger(__name__)


class DiscordAgentBot(commands.Bot):
    """Main bot — hybrid commands, services, and cogs."""

    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.guilds = True

        act_type_str = self._load_config().get("bot", {}).get("activity_type", "playing").lower()
        act_name = self._load_config().get("bot", {}).get("activity", "與使用者對話")
        try:
            act_type = discord.ActivityType[act_type_str]
        except KeyError:
            act_type = discord.ActivityType.playing
        activity = discord.Activity(type=act_type, name=act_name)

        super().__init__(
            command_prefix=self._get_prefix,
            intents=intents,
            activity=activity,
            help_command=None,
        )

        # ── config ──
        self.config = self._load_config()
        self.settings = self._load_settings()

        # ── env secrets ──
        self.agnes_keys = [k.strip() for k in os.getenv("AGNES_API_KEYS", "").split(",") if k.strip()]
        self.exa_keys = [k.strip() for k in os.getenv("EXA_API_KEY", "").split(",") if k.strip()]
        self.nvidia_key = os.getenv("NVIDIA_NIM_API_KEY", "")
        self.developer_ids = [d.strip() for d in os.getenv("DEVELOPER_IDS", "").split(",") if d.strip()]

    # ── config loading ──

    @staticmethod
    def _get_prefix(bot: commands.Bot, message: discord.Message) -> str:
        return bot.config.get("bot", {}).get("prefix", "!")

    def _load_config(self) -> dict:
        path = Path(__file__).parent / "config" / "settings.yaml"
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f)

    def _load_settings(self) -> dict:
        path = Path(__file__).parent / "config" / "settings.yaml"
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f)["bot"]

    # ── setup hook ──

    async def setup_hook(self) -> None:
        logger.info("Initialising services…")

        # 1 — data directory & JSON files
        from core.data_manager import DataManager
        DataManager.init()

        # 1b — stats tracker
        from core.stats import StatsTracker
        self.stats = StatsTracker()

        # 2 — AI client
        from core.ai_client import AIClient
        ai_client = AIClient(
            agnes_api_keys=self.agnes_keys,
            nvidia_api_key=self.nvidia_key,
            agnes_base_url=self.config.get("agnes", {}).get("base_url", "https://apihub.agnes-ai.com/v1"),
            nvidia_base_url=self.config.get("nvidia_nim", {}).get("base_url", "https://integrate.api.nvidia.com/v1"),
        )

        # 3 — services
        from core.agnes import AgnesClient
        from core.exa import ExaClient
        from core.nvidia_nim import NvidiaNIMClient
        from core.memory import Memory

        agnes_cfg = self.config.get("agnes", {})
        exa_cfg = self.config.get("exa", {})
        nim_cfg = self.config.get("nvidia_nim", {})
        mem_cfg = self.config.get("memory", {})

        self.agnes = AgnesClient(
            ai_client=ai_client,
            text_model=agnes_cfg.get("text_model", "agnes-2.0-flash"),
            image_model=agnes_cfg.get("image_model", "agnes-image-2.1-flash"),
        )
        self.tavily = None
        self.exa = ExaClient(api_keys=self.exa_keys, max_results=exa_cfg.get("max_results", 10))
        self.nim = NvidiaNIMClient(
            ai_client=ai_client,
            model=nim_cfg.get("model", "meta/llama-guard-4-12b"),
        )
        self.memory = Memory(
            db_path=mem_cfg.get("db_path", "data/memory.db"),
            max_messages=mem_cfg.get("max_messages_per_user", 50),
            summary_threshold=mem_cfg.get("summary_threshold", 20),
        )

        # 4 — coordinator
        from core.agent import AgentCoordinator
        from core.retry import RetryConfig

        self.coordinator = AgentCoordinator(
            agnes=self.agnes,
            exa=self.exa,
            nim_client=self.nim,
            memory=self.memory,
            stats=self.stats,
            retry_config=RetryConfig(max_retries=1, base_delay=1.0, max_delay=30.0),
            config=self.settings,
            bot=self,
        )

        # 5 — load cogs
        from cogs.agent import AgentCog
        from cogs.admin import AdminCog
        from cogs.user_settings import UserSettingsCog
        from cogs.help import HelpCog

        await self.add_cog(AgentCog(self, self.coordinator))
        await self.add_cog(AdminCog(self))
        await self.add_cog(UserSettingsCog(self))
        await self.add_cog(HelpCog(self))

        # 6 — sync slash commands
        await self.tree.sync()
        logger.info("All cogs loaded and commands synced.")

    # ── events ──

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id)
        logger.info("Connected to %d guilds", len(self.guilds))
        logger.info("=" * 50)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        """Global error handler."""
        if isinstance(error, commands.CommandNotFound):
            return  # silently ignore
        logger.error("Unhandled command error: %s", error)


async def main() -> None:
    bot = DiscordAgentBot()
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        logger.error("DISCORD_TOKEN not found in environment!")
        sys.exit(1)

    try:
        await bot.start(token)
    except KeyboardInterrupt:
        logger.info("Bot stopped manually")
    except Exception as e:
        logger.error("Bot crashed: %s", e)
        raise


if __name__ == "__main__":
    asyncio.run(main())
