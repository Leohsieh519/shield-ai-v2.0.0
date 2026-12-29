import secrets
import shutil
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from structlog.testing import capture_logs

from shield_ai.adapters.discord.quota_admin import QUOTA_KEYS
from shield_ai.agent.ask_user import ask_user_tool
from shield_ai.app.container import (
    SYSTEM_PROMPT,
    TOOL_GUIDE,
    agent_services,
    catalog_seed,
    key_env,
    quota_defaults,
    system_prompt,
)
from shield_ai.app.settings import Settings
from shield_ai.control.quotas import DAILY_BUDGET, RATE_KEYS
from shield_ai.providers.keypool import KEY_ENV_NAME
from shield_ai.providers.vendors import STARTER_MODELS, VENDORS
from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.chat_guard import ChatGuard
from shield_ai.safety.moderation.llm_guard import LlmGuard
from shield_ai.skills import BUILTIN_DIR
from shield_ai.storage.catalog import (
    CatalogRepo,
    ModelRecord,
    NewModel,
    NewProvider,
    ProviderRecord,
    RoleRecord,
)
from shield_ai.storage.db import create_engine
from shield_ai.storage.models import Base
from shield_ai.tools.builtin.discord_lookup import make_discord_lookup
from shield_ai.tools.builtin.recall import make_recall
from shield_ai.tools.builtin.remember import make_remember
from shield_ai.tools.registry import TOOL_NAMES


@pytest.fixture(autouse=True)
def _no_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """在沒有 .env 的目錄執行，清掉開發者 shell 裡可能有的廠商金鑰。"""
    monkeypatch.chdir(tmp_path)
    for vendor in VENDORS:
        monkeypatch.delenv(vendor.key_env, raising=False)


@pytest.fixture(autouse=True)
async def _tables(tmp_path: Path) -> None:
    """正式啟動時由 migration 建表（__main__.py）；這裡直接建。"""
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'c.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()


async def _catalog(
    tmp_path: Path,
) -> tuple[list[ProviderRecord], list[ModelRecord], list[RoleRecord]]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'c.db'}")
    repo = CatalogRepo(async_sessionmaker(engine, expire_on_commit=False))
    result = (await repo.providers(), await repo.models(), await repo.roles())
    await engine.dispose()
    return result


def _settings(tmp_path: Path, **kwargs: object) -> Settings:
    # 明確給值，不受開發者 shell 裡 export 的 EXA_API_KEY、CWA_API_KEY 影響
    kwargs.setdefault("exa_api_key", None)
    kwargs.setdefault("searxng_url", None)
    kwargs.setdefault("cwa_api_key", None)
    kwargs.setdefault("ncdr_proxy_url", None)
    return Settings(
        discord_token="t",  # type: ignore[arg-type]
        master_key=secrets.token_urlsafe(32),  # type: ignore[arg-type]
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'c.db'}",
        **kwargs,  # type: ignore[arg-type]
    )


async def test_agent_without_keys(tmp_path: Path) -> None:
    # #104：沒有主 key 了，Agent 一律建立；沒有能用的模型時回答「目前沒有可用的模型」
    async with agent_services(_settings(tmp_path)) as services:
        assert services.catalog.providers() == ()
        assert services.agent._moderator is None  # 本機開發：審查關閉


async def test_builds_agent_with_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEYS", "fake-key")
    async with agent_services(_settings(tmp_path, memory_max_turns=3)) as services:
        assert services.agent._memory is services.memory
        assert services.memory._max_turns == 3
        assert services.agent._long_term is not None
        assert services.agent._incognito is services.incognito
        assert list(services.agent._tools) == [
            "fetch_url",
            "calculate",
            "current_time",
            "create_file",
            "read_attachment",
            "remember",
            "recall",
            "forget",
            "discord_lookup",
            "schedule_task",
            "list_tasks",
            "cancel_task",
            "plan",
            "ask_user",
        ]


async def test_web_search_only_with_exa_key(tmp_path: Path) -> None:
    async with agent_services(_settings(tmp_path, exa_api_key="fake-exa")) as services:
        assert list(services.agent._tools) == [
            "web_search",
            "fetch_url",
            "calculate",
            "current_time",
            "create_file",
            "read_attachment",
            "remember",
            "recall",
            "forget",
            "discord_lookup",
            "schedule_task",
            "list_tasks",
            "cancel_task",
            "plan",
            "ask_user",
        ]


async def test_cwa_tools_only_with_cwa_key(tmp_path: Path) -> None:
    async with agent_services(_settings(tmp_path, cwa_api_key="fake-cwa")) as services:
        assert list(services.agent._tools) == [
            "fetch_url",
            "calculate",
            "current_time",
            "create_file",
            "read_attachment",
            "cwa_forecast",
            "cwa_observation",
            "remember",
            "recall",
            "forget",
            "discord_lookup",
            "schedule_task",
            "list_tasks",
            "cancel_task",
            "plan",
            "ask_user",
        ]


async def test_ncdr_alerts_only_with_proxy(tmp_path: Path) -> None:
    settings = _settings(tmp_path, ncdr_proxy_url="http://u:p@10.0.0.5:8888")
    async with agent_services(settings) as services:
        assert "ncdr_alerts" in services.agent._tools


async def test_image_tools_only_with_image_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #125：image 角色有模型才提供 image_gen、image_edit（不在上面的測試裡出現）
    monkeypatch.setenv("AGNES_API_KEYS", "fake-agnes")
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'c.db'}")
    repo = CatalogRepo(async_sessionmaker(engine, expire_on_commit=False))
    agnes = NewProvider(
        "agnes",
        "openai_chat",
        "https://apihub.agnes-ai.com/v1",
        "AGNES_API_KEYS",
        models=(NewModel("agnes-image-2.1-flash", "Agnes Image", "image"),),
    )
    await repo.seed_if_empty([agnes], {"image": [("agnes", "agnes-image-2.1-flash")]})
    await engine.dispose()
    async with agent_services(_settings(tmp_path)) as services:
        names = list(services.agent._tools)
        # 記憶工具（#136）接在既有工具後面，所以只看兩個生圖工具相鄰
        assert names[names.index("image_gen") + 1] == "image_edit"


async def test_production_without_moderation_fails_closed(tmp_path: Path) -> None:
    # 正式環境沒有審查模型：bot 照常上線，但審查器的鏈是空的 → 拒絕回答（02 §4.3）
    async with agent_services(_settings(tmp_path, app_env="production")) as services:
        moderator = services.agent._moderator
        assert moderator is not None and list(moderator._providers()) == []


async def test_moderation_from_role(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 審查模型來自目錄的 moderation 角色（第一次啟動時依 NVIDIA_NIM_API_KEYS 建立）
    monkeypatch.setenv("NVIDIA_NIM_API_KEYS", "nim")
    async with agent_services(_settings(tmp_path)) as services:
        catalog = services.catalog
        moderator = services.agent._moderator
        assert moderator is not None
        assert [p.name for p in moderator._providers()] == [
            "nvidia/llama-3.1-nemotron-safety-guard-8b-v3"
        ]
        nim = catalog.providers()[0]
        await catalog.add_model(nim.id, NewModel("guard-b", "guard-b", "moderation"), actor_id=1)
        first, second = (m.id for m in catalog.models(nim.id))
        await catalog.set_role("moderation", [first, second], actor_id=1)
        assert [type(g) for g in moderator._providers()] == [ChatGuard, LlmGuard]
        # 每次審查都建新的審查器，同時送審的上限仍依模型共用（#102）
        a, again = moderator._providers()[0], moderator._providers()[0]
        assert a is not again and a._limit is again._limit  # type: ignore[attr-defined]
        assert a._limit is not moderator._providers()[1]._limit  # type: ignore[attr-defined]
        # /admin 改了角色，不用重啟就換成新的鏈（#90）
        await catalog.set_role("moderation", [second], actor_id=1)
        assert [p.name for p in moderator._providers()] == ["guard-b"]
        nemo = await catalog.add_model(
            nim.id, NewModel("NemoGuard-8B", "nemo", "moderation"), actor_id=1
        )
        await catalog.set_role("moderation", [nemo], actor_id=1)
        assert isinstance(moderator._providers()[0], ChatGuard)
        # 圖片審查：看不到圖的一般模型可能照樣回答安全，要跳過（#662）
        await catalog.set_role("moderation_image", [second, nemo], actor_id=1)
        assert [type(g) for g in moderator._image_providers()] == [ChatGuard]
        assert [g.name for g in services.image_review_chain()] == ["NemoGuard-8B"]
        await catalog.set_capability(second, "vision", True, actor_id=1)
        assert [type(g) for g in moderator._image_providers()] == [LlmGuard, ChatGuard]


async def test_backup_without_key_is_not_skipped_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """備援沒有金鑰時留在鏈裡（輪到時寫日誌）；全部都沒有金鑰才當成沒有設定（#575）。"""
    monkeypatch.setenv("NVIDIA_NIM_API_KEYS", "nim")
    async with agent_services(_settings(tmp_path)) as services:
        catalog, moderator = services.catalog, services.agent._moderator
        assert moderator is not None
        nim = catalog.models(catalog.providers()[0].id)[0].id
        backup = NewModel("titan", "titan", "moderation")
        await catalog.add_provider(
            NewProvider("aither", "openai_chat", "https://x/v1", "AITHER_API_KEYS", (backup,)),
            actor_id=1,
        )
        [titan] = [m.id for m in catalog.models() if m.model_id == "titan"]
        await catalog.set_role("moderation", [nim, titan], actor_id=1)
        with capture_logs() as logs:
            guards = moderator._providers()
            with pytest.raises(ModerationUnavailable, match="沒有可用的金鑰"):
                await guards[1].classify("你好")
        assert [g.name for g in guards][1:] == ["titan"]
        assert [e["model"] for e in logs if e["event"] == "moderation_no_key"] == ["titan"]
        await catalog.set_role("moderation", [titan], actor_id=1)
        assert list(moderator._providers()) == []


def test_key_env_reads_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 主機的金鑰在 .env：/admin 新增的供應商（例如 QWEN_API_KEYS）也要讀得到
    env_file = tmp_path / ".env"
    env_file.write_text("QWEN_API_KEYS=q1,q2\nDEEPSEEK_API_KEYS=from-file\nEMPTY_API_KEY=\n")
    monkeypatch.setenv("DEEPSEEK_API_KEYS", "from-environ")
    env = key_env(str(env_file))
    assert env["QWEN_API_KEYS"] == "q1,q2"
    assert env["DEEPSEEK_API_KEYS"] == "from-environ"  # 環境變數優先
    assert "EMPTY_API_KEY" not in env


def test_key_env_hides_other_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # #97 審查：目錄只能參照 *_API_KEY(S)，主機的其他機密不能被 /admin 的 key_env 指到
    env_file = tmp_path / ".env"
    env_file.write_text("DISCORD_TOKEN=bot\nMASTER_KEY=master\nBACKUP_KEY=backup\n")
    monkeypatch.setenv("DISCORD_TOKEN", "bot")
    monkeypatch.setenv("SOME_API_KEY_BACKUP", "x")  # 只是包含 API_KEY 不算
    env = key_env(str(env_file))
    assert not {"DISCORD_TOKEN", "MASTER_KEY", "BACKUP_KEY", "SOME_API_KEY_BACKUP"} & env.keys()


async def test_catalog_seeded_from_vendor_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #104：目錄是空的時候，有金鑰的內建廠商建成供應商；DeepSeek 與 NIM 另外帶入角色
    for name in ("DEEPSEEK_API_KEYS", "QWEN_API_KEYS", "NVIDIA_NIM_API_KEYS", "ANTHROPIC_API_KEYS"):
        monkeypatch.setenv(name, "k")
    async with agent_services(_settings(tmp_path)):
        pass
    providers, models, roles = await _catalog(tmp_path)

    # Anthropic 有適配器了（#119），有金鑰就建，但不帶入角色
    assert [(p.name, p.base_url, p.key_ref, p.extra) for p in providers] == [
        (
            "deepseek",
            "https://api.deepseek.com",
            "DEEPSEEK_API_KEYS",
            {"price_schedule": "deepseek"},
        ),
        (
            "qwen",
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "QWEN_API_KEYS",
            {"price_schedule": "flat"},
        ),
        (
            "nvidia-nim",
            "https://integrate.api.nvidia.com/v1",
            "NVIDIA_NIM_API_KEYS",
            {"price_schedule": "flat"},
        ),
        (
            "anthropic",
            "https://api.anthropic.com",
            "ANTHROPIC_API_KEYS",
            {"price_schedule": "flat"},
        ),
    ]
    by_id = {m.model_id: m for m in models}
    flash = by_id["deepseek-flash"]
    assert (flash.kind, flash.price_in, flash.price_out, flash.price_cache_hit) == (
        "chat",
        0.3,
        1.2,
        0.006,
    )
    role = {r.role: r for r in roles}
    assert role["default"].model_id == flash.id
    assert role["moderation"].model_id == by_id["nvidia/llama-3.1-nemotron-safety-guard-8b-v3"].id


async def test_catalog_not_overwritten_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEYS", "k")
    async with agent_services(_settings(tmp_path)):
        pass
    # 重啟時多了金鑰也不覆蓋：之後以 DB（/admin）為準
    monkeypatch.setenv("QWEN_API_KEYS", "k")
    async with agent_services(_settings(tmp_path)):
        pass
    providers, _, _ = await _catalog(tmp_path)
    assert [p.name for p in providers] == ["deepseek"]


def test_seed_without_keys_is_empty() -> None:
    # 沒有任何金鑰：不建目錄，下次啟動（補上金鑰後）再建
    assert catalog_seed({}) == ([], {})


def test_vendors_are_consistent() -> None:
    assert len({v.name for v in VENDORS}) == len({v.key_env for v in VENDORS}) == len(VENDORS)
    for v in VENDORS:
        assert KEY_ENV_NAME.fullmatch(v.key_env) and v.key_env.endswith("_API_KEYS")
        assert v.base_url.startswith("https://")
    ready = {v.name for v in VENDORS if v.adapter is not None}
    assert set(STARTER_MODELS) <= ready


def test_quota_defaults_cover_every_quota_key(tmp_path: Path) -> None:
    # `/admin` 方案與額度頁顯示的預設：每個能設定的 key 都要有，值來自設定
    defaults = quota_defaults(_settings(tmp_path, quota_user_rate_per_minute=7))
    assert set(defaults) == {item.key for item in QUOTA_KEYS}
    assert defaults[RATE_KEYS["user"]] == 7 and defaults[DAILY_BUDGET] == 3.0


def test_tool_guide_names_real_tools() -> None:
    """工具使用準則提到的工具名稱都存在：工具改名時準則要跟著改（#233）。"""
    names = {make_recall(None, None, None).name, make_remember(None, None, None).name}  # type: ignore[arg-type]
    names |= {ask_user_tool().name, make_discord_lookup(None).name}  # type: ignore[arg-type]
    names |= set(TOOL_NAMES)
    for name in ("recall", "remember", "ask_user", "discord_lookup", "web_search", "fetch_url"):
        assert name in TOOL_GUIDE and name in names
    assert "deep-research" in TOOL_GUIDE and (BUILTIN_DIR / "deep-research").is_dir()
    assert SYSTEM_PROMPT.endswith(TOOL_GUIDE)


def test_system_prompt_names_creator_only_when_configured() -> None:
    named = system_prompt("小明")
    assert named.startswith(SYSTEM_PROMPT) and "你的創造者是「小明」" in named
    assert "哪間公司或團隊" in named  # 只寫「是誰做的」時，問公司會答成供應商
    assert "以這裡為準" in named  # 供應商自己的提示可能寫了別的開發者
    assert "自稱創造者" in named  # 自稱的不算（#597）
    assert "沒有設定創造者" in system_prompt(None) and "「小明」" not in system_prompt(None)


async def test_researcher_from_deployment_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 模擬部署的專案根目錄。使用 repo 的實際宣告，不讀開發者的 .env。
    monkeypatch.delenv("MAX_DELEGATES", raising=False)
    config = tmp_path / "config"
    (config / "agents").mkdir(parents=True)
    file = Path("config/agents/researcher.yaml")
    shutil.copyfile(Path(__file__).parents[3] / file, file)
    (config / "default.yaml").write_text("max_delegates: 2", encoding="utf-8")
    async with agent_services(_settings(tmp_path, exa_api_key="fake")) as services:
        agent = services.agent
        assert agent._max_delegates == 2
        assert agent._tools["delegate"].flag == "tools.delegate"
        researcher = agent._agents["researcher"]
        assert researcher.model == "fast" and researcher.max_steps == 12
        assert researcher.tools == ["web_search", "fetch_url"]
    async with agent_services(_settings(tmp_path)) as services:
        assert "delegate" not in services.agent._tools  # 沒有註冊 web_search
        research = next(s for s in services.skills if s.name == "deep-research")
        assert set(research.tools) == {"web_search", "fetch_url", "create_file"}
