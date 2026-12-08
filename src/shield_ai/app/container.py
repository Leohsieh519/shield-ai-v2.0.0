"""組裝 Agent 的依賴（01 §10 第 4 點：只有這裡組裝，模組本身不讀設定）。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

import aiohttp
import structlog
from sqlalchemy.ext.asyncio import async_sessionmaker

from shield_ai.agent.loop import AgentLoop
from shield_ai.agent.planner import Planner
from shield_ai.app.settings import Settings
from shield_ai.control.quotas import TrialQuota
from shield_ai.memory.session import ConversationMemory
from shield_ai.observability.cost import Price, UsageRecorder, always_peak, is_deepseek_peak
from shield_ai.providers.adapters.openai_chat import OpenAIChatProvider
from shield_ai.safety import netguard
from shield_ai.safety.moderation.chat_guard import ChatGuard
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.storage.catalog import CatalogRepo, NewModel, NewProvider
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


def _moderator(settings: Settings, http: aiohttp.ClientSession) -> Moderator | None:
    api_key = settings.nim_api_key
    if api_key is None:
        log.warning("未設定 NVIDIA_NIM_API_KEY，內容審查關閉（只限本機開發）")
        return None
    return Moderator(
        [
            ChatGuard(
                http,
                api_key=api_key.get_secret_value(),
                model=model,
                base_url=settings.moderation_base_url,
            )
            for model in settings.moderation_models
        ]
    )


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
            # 目前執行期還是讀設定；#89 才改成從目錄取模型
            if await CatalogRepo(sessions).seed_if_empty(*catalog_seed(settings)):
                log.info("已從設定建立模型目錄")
            usage = UsageRepo(sessions)
            session_repo = SessionRepo(sessions)
            memory = ConversationMemory(
                ConversationRepo(sessions),
                max_turns=settings.memory_max_turns,
                max_chars=settings.memory_max_chars,
                idle=timedelta(hours=settings.memory_idle_hours),
            )
            provider = OpenAIChatProvider(
                http, base_url=settings.agent_base_url, api_key=api_key.get_secret_value()
            )
            agent = AgentLoop(
                provider,
                model=settings.agent_model,
                model_name=settings.agent_model,
                tools=_tools(settings, http, web),
                system_prompt=SYSTEM_PROMPT,
                max_input_chars=settings.agent_max_input_chars,
                memory=memory,
                quota=TrialQuota(
                    usage,
                    daily_turns_per_user=settings.quota_daily_turns_per_user,
                    daily_budget_usd=settings.quota_daily_budget_usd,
                    monthly_budget_usd=settings.quota_monthly_budget_usd,
                ),
                planner=Planner(),
                sessions=session_repo,
                moderator=_moderator(settings, http),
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
            yield AgentServices(agent, memory, session_repo)
    finally:
        await engine.dispose()
