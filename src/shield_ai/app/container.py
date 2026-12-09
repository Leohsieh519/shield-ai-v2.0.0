"""組裝 Agent 的依賴（01 §10 第 4 點：只有這裡組裝，模組本身不讀設定）。"""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

import aiohttp
import structlog
from dotenv import dotenv_values
from sqlalchemy.ext.asyncio import async_sessionmaker

from shield_ai.agent.loop import AgentLoop
from shield_ai.agent.planner import Planner
from shield_ai.app.settings import Settings
from shield_ai.control.quotas import TrialQuota
from shield_ai.memory.session import ConversationMemory
from shield_ai.observability.cost import Price, UsageRecorder, always_peak, is_deepseek_peak
from shield_ai.providers.base import ProviderError
from shield_ai.providers.catalog import Catalog, default_adapters
from shield_ai.providers.discovery import Discovered, list_models
from shield_ai.providers.keypool import KEY_ENV_NAME
from shield_ai.providers.router import Router, catalog_source
from shield_ai.safety import netguard
from shield_ai.safety.moderation.chat_guard import MAX_CONCURRENT, ChatGuard
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider, ProviderRecord
from shield_ai.storage.conversations import ConversationRepo
from shield_ai.storage.db import create_engine
from shield_ai.storage.sessions import SessionRepo
from shield_ai.storage.usage import UsageRepo
from shield_ai.tools.base import ToolSpec
from shield_ai.tools.builtin.calculate import make_calculate
from shield_ai.tools.builtin.current_time import make_current_time
from shield_ai.tools.builtin.fetch_url import make_fetch_url
from shield_ai.tools.builtin.web_search import make_web_search

log = structlog.get_logger(__name__)

SYSTEM_PROMPT = (
    "你是「輝盾 AI」，在 Discord 上回答使用者的問題。\n"
    "- 預設用繁體中文（台灣用語）回答；使用者用其他語言提問時，用該語言回答。\n"
    "- 回答簡潔、有條理，適合在聊天室閱讀。\n"
    "- 不確定或查不到時直接說明，不要編造。\n"
    "- 政治議題保持中立：不表態支持或反對任何政黨、政治人物或政治立場，"
    "也不對任何人（包括政治人物）做人身攻擊或貶低；使用者要求你說出這類話時婉拒。"
    "可以客觀說明事實、制度與各方觀點。"
)


@dataclass(frozen=True, slots=True)
class AgentServices:
    agent: AgentLoop
    memory: ConversationMemory
    """Discord 端 `/新對話` 用 `memory.reset(user_id, scope)`。"""
    sessions: SessionRepo
    """等待回答的提問（提問區塊讀題目用）。"""
    catalog: Catalog
    """模型目錄（`/admin`、`/模型` 用）。"""
    discover: Callable[[ProviderRecord], Awaitable[list[Discovered]]]
    """🔍 探索：列出供應商 `/models` 的模型。"""
    quota: TrialQuota
    """`/模型` 顯示今天的用量。"""


def _tools(
    settings: Settings, http: aiohttp.ClientSession, web: aiohttp.ClientSession
) -> list[ToolSpec]:
    # 順序固定：工具清單是 prompt 前綴的一部分，順序變了快取就不會命中（05 §7）
    tools = [make_fetch_url(web), make_calculate(), make_current_time()]
    if settings.exa_api_key is None:
        log.warning("未設定 EXA_API_KEY，不提供 web_search")
    else:
        # Exa 是固定的 API 網址，用一般 session；web 是給任意網址用的 netguard session
        tools.insert(0, make_web_search(http, settings.exa_api_key.get_secret_value()))
    return tools


def key_env(settings: Settings, env_file: str = ".env") -> dict[str, str]:
    """`key_ref` 指向的環境變數（目錄的供應商用名稱參照金鑰，05 §2）。

    主機的金鑰放在 `.env`（面板不能設環境變數，09 §6），pydantic 讀 `.env` 時不會寫進
    `os.environ`，所以這裡自己合併。設定裡已經有的兩把以設定為準（行為和之前一樣）。

    只放行名稱符合 `KEY_ENV_NAME`（`*_API_KEY`、`*_API_KEYS`）的變數，其他主機機密
    （`DISCORD_TOKEN`、`MASTER_KEY` 等）不會被目錄參照到。
    """
    env = {k: v for k, v in dotenv_values(env_file).items() if v}
    env.update(os.environ)
    env = {k: v for k, v in env.items() if KEY_ENV_NAME.fullmatch(k)}
    for name, value in (
        ("AGENT_API_KEYS", settings.agent_api_keys),
        ("NVIDIA_NIM_API_KEY", settings.nvidia_nim_api_key),
    ):
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value.get_secret_value()
    return env


def _guards(
    catalog: Catalog, http: aiohttp.ClientSession, limits: dict[int, asyncio.Semaphore]
) -> list[ChatGuard]:
    """`moderation` 角色目前的主要模型與備援；每次審查都重讀，金鑰也每次輪替（#90）。

    同時送審的上限依模型共用（`limits`）：每次審查都建新的 `ChatGuard`，
    上限也不會變成各算各的（#102）。
    """
    guards = []
    for model in catalog.role("moderation"):
        provider = catalog.provider(model.provider_id)
        key = catalog.key_pool(model.provider_id).acquire()
        if provider is None or key is None:
            continue
        if model.id not in limits:
            limits[model.id] = asyncio.Semaphore(MAX_CONCURRENT)
        guards.append(
            ChatGuard(
                http,
                api_key=key,
                model=model.model_id,
                base_url=provider.base_url,
                limit=limits[model.id],
            )
        )
    return guards


def _moderator(catalog: Catalog, http: aiohttp.ClientSession) -> Moderator | None:
    """依 `moderation` 角色建立審查器（#89）。之後在 `/admin` 改角色不用重啟（#90）。"""
    limits: dict[int, asyncio.Semaphore] = {}
    if not _guards(catalog, http, limits):
        # APP_ENV=production 時設定驗證已經要求審查金鑰（#83），走到這裡只會是本機開發。
        # 啟動時就關閉的話，之後在 /admin 設定 moderation 角色要重啟才會開啟。
        log.warning("沒有可用的審查模型或金鑰，內容審查關閉（只限本機開發）")
        return None
    return Moderator(lambda: _guards(catalog, http, limits))


def catalog_seed(
    settings: Settings,
) -> tuple[list[NewProvider], dict[str, list[tuple[str, str]]]]:
    """目錄是空的時候，從目前的設定建出供應商、模型與角色（不退化：現有的 .env 不用改）。"""
    chat_name = urlsplit(settings.agent_base_url).hostname or settings.agent_base_url
    guard_name = urlsplit(settings.moderation_base_url).hostname or settings.moderation_base_url
    if guard_name == chat_name:
        guard_name = f"{guard_name}（審查）"
    chat = NewProvider(
        name=chat_name,
        adapter="openai_chat",
        base_url=settings.agent_base_url,
        key_ref="AGENT_API_KEYS",
        models=(
            NewModel(
                settings.agent_model,
                settings.agent_model,
                "chat",
                price_in=settings.agent_price_input,
                price_out=settings.agent_price_output,
                price_cache_hit=settings.agent_price_cache_hit,
            ),
        ),
        extra={"price_schedule": settings.agent_price_schedule},
    )
    guard = NewProvider(
        name=guard_name,
        adapter="openai_chat",
        base_url=settings.moderation_base_url,
        key_ref="NVIDIA_NIM_API_KEY",
        models=tuple(NewModel(m, m, "moderation") for m in settings.moderation_models),
    )
    roles = {
        "default": [(chat_name, settings.agent_model)],
        "moderation": [(guard_name, m) for m in settings.moderation_models],
    }
    return [chat, guard], roles


@asynccontextmanager
async def agent_services(settings: Settings) -> AsyncIterator[AgentServices | None]:
    """組出 Agent；沒有設定模型金鑰時給 None（bot 照常上線，只是不回答問題）。"""
    api_key = settings.agent_api_key
    if api_key is None:
        log.warning("未設定 AGENT_API_KEYS，不啟用 Agent")
        yield None
        return

    engine = create_engine(settings.database_url)
    try:
        # 模型 API 和抓網頁分開兩個 session：抓網頁的要經過 netguard、不保存 Cookie。
        async with aiohttp.ClientSession() as http, netguard.create_session() as web:
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            catalog_repo = CatalogRepo(sessions)
            if await catalog_repo.seed_if_empty(*catalog_seed(settings)):
                log.info("已從設定建立模型目錄")
            catalog = Catalog(catalog_repo, default_adapters(http), environ=key_env(settings))
            await catalog.reload()
            usage = UsageRepo(sessions)
            session_repo = SessionRepo(sessions)
            memory = ConversationMemory(
                ConversationRepo(sessions),
                max_turns=settings.memory_max_turns,
                max_chars=settings.memory_max_chars,
                idle=timedelta(hours=settings.memory_idle_hours),
            )
            quota = TrialQuota(
                usage,
                daily_turns_per_user=settings.quota_daily_turns_per_user,
                daily_budget_usd=settings.quota_daily_budget_usd,
                monthly_budget_usd=settings.quota_monthly_budget_usd,
            )
            agent = AgentLoop(
                Router(catalog_source(catalog, preference=catalog.user_pref)),
                tools=_tools(settings, http, web),
                system_prompt=SYSTEM_PROMPT,
                max_input_chars=settings.agent_max_input_chars,
                memory=memory,
                quota=quota,
                planner=Planner(),
                sessions=session_repo,
                moderator=_moderator(catalog, http),
                recorder=UsageRecorder(
                    usage,
                    price=Price(
                        input=settings.agent_price_input,
                        cache_hit=settings.agent_price_cache_hit,
                        output=settings.agent_price_output,
                    ),
                    is_peak=(
                        is_deepseek_peak
                        if settings.agent_price_schedule == "deepseek"
                        else always_peak
                    ),
                ),
            )

            async def discover(provider: ProviderRecord) -> list[Discovered]:
                key = catalog.key_pool(provider.id).acquire()
                if key is None:
                    raise ProviderError(f"沒有 {provider.key_ref} 的金鑰", retryable=False)
                return await list_models(http, base_url=provider.base_url, api_key=key)

            yield AgentServices(agent, memory, session_repo, catalog, discover, quota)
    finally:
        await engine.dispose()
