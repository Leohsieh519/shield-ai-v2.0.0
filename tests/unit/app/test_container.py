import secrets
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from shield_ai.app.container import agent_services, catalog_seed, key_env
from shield_ai.app.settings import Settings
from shield_ai.storage.catalog import CatalogRepo, ModelRecord, ProviderRecord, RoleRecord
from shield_ai.storage.db import create_engine
from shield_ai.storage.models import Base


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
    # 明確給值，不受開發者 shell 裡 export 的 EXA_API_KEY 影響
    kwargs.setdefault("exa_api_key", None)
    kwargs.setdefault("nvidia_nim_api_key", None)
    return Settings(
        discord_token="t",  # type: ignore[arg-type]
        master_key=secrets.token_urlsafe(32),  # type: ignore[arg-type]
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'c.db'}",
        **kwargs,  # type: ignore[arg-type]
    )


async def test_no_key_disables_agent(tmp_path: Path) -> None:
    async with agent_services(_settings(tmp_path)) as services:
        assert services is None


async def test_builds_agent_with_memory(tmp_path: Path) -> None:
    settings = _settings(tmp_path, agent_api_keys="fake-key", memory_max_turns=3)
    async with agent_services(settings) as services:
        assert services is not None
        assert services.agent._memory is services.memory
        assert services.memory._max_turns == 3
        assert list(services.agent._tools) == [
            "fetch_url",
            "calculate",
            "current_time",
            "plan",
            "ask_user",
        ]


async def test_web_search_only_with_exa_key(tmp_path: Path) -> None:
    settings = _settings(tmp_path, agent_api_keys="fake-key", exa_api_key="fake-exa")
    async with agent_services(settings) as services:
        assert services is not None
        assert list(services.agent._tools) == [
            "web_search",
            "fetch_url",
            "calculate",
            "current_time",
            "plan",
            "ask_user",
        ]


async def test_moderation_off_without_nim_key(tmp_path: Path) -> None:
    async with agent_services(_settings(tmp_path, agent_api_keys="k")) as services:
        assert services is not None and services.agent._moderator is None


async def test_moderation_from_role(tmp_path: Path) -> None:
    # 審查模型來自目錄的 moderation 角色（第一次啟動時從設定匯入）
    settings = _settings(
        tmp_path,
        agent_api_keys="k",
        nvidia_nim_api_key="nim",
        moderation_models=["guard-a", "guard-b"],
    )
    async with agent_services(settings) as services:
        assert services is not None
        moderator = services.agent._moderator
        assert moderator is not None
        assert [p.name for p in moderator._providers()] == ["guard-a", "guard-b"]
        # 每次審查都建新的 ChatGuard，同時送審的上限仍依模型共用（#102）
        first, again = moderator._providers()[0], moderator._providers()[0]
        assert first is not again and first._limit is again._limit  # type: ignore[attr-defined]
        assert first._limit is not moderator._providers()[1]._limit  # type: ignore[attr-defined]
        # /admin 改了角色，不用重啟就換成新的鏈（#90）
        guard_b = services.catalog.role("moderation")[1]
        await services.catalog.set_role("moderation", [guard_b.id])
        assert [p.name for p in moderator._providers()] == ["guard-b"]


def test_key_env_reads_dotenv_and_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 主機的金鑰在 .env：/admin 新增的供應商（例如 QWEN_API_KEYS）也要讀得到
    env_file = tmp_path / ".env"
    env_file.write_text("QWEN_API_KEYS=q1,q2\nAGENT_API_KEYS=from-file\nEMPTY_API_KEY=\n")
    monkeypatch.delenv("QWEN_API_KEYS", raising=False)
    env = key_env(_settings(tmp_path, agent_api_keys="from-settings"), str(env_file))
    assert env["QWEN_API_KEYS"] == "q1,q2"
    assert env["AGENT_API_KEYS"] == "from-settings"  # 設定已經有的以設定為準
    assert "NVIDIA_NIM_API_KEY" not in env and "EMPTY_API_KEY" not in env


def test_key_env_hides_other_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # #97 審查：目錄只能參照 *_API_KEY(S)，主機的其他機密不能被 /admin 的 key_env 指到
    env_file = tmp_path / ".env"
    env_file.write_text("DISCORD_TOKEN=bot\nMASTER_KEY=master\nBACKUP_KEY=backup\n")
    monkeypatch.setenv("DISCORD_TOKEN", "bot")
    monkeypatch.setenv("SOME_API_KEY_BACKUP", "x")  # 只是包含 API_KEY 不算
    env = key_env(_settings(tmp_path), str(env_file))
    assert not {"DISCORD_TOKEN", "MASTER_KEY", "BACKUP_KEY", "SOME_API_KEY_BACKUP"} & env.keys()


async def test_catalog_seeded_from_settings(tmp_path: Path) -> None:
    # 不退化：catalog 是空的時候，照目前的設定建出聊天與審查兩組
    settings = _settings(
        tmp_path,
        agent_api_keys="k",
        agent_base_url="https://api.deepseek.com",
        agent_model="deepseek-flash",
        agent_price_input=0.3,
        agent_price_output=1.2,
        agent_price_cache_hit=0.006,
        agent_price_schedule="deepseek",
        moderation_models=["guard-a", "guard-b"],
    )
    async with agent_services(settings) as services:
        assert services is not None
    providers, models, roles = await _catalog(tmp_path)

    assert [(p.name, p.base_url, p.key_ref, p.extra) for p in providers] == [
        (
            "api.deepseek.com",
            "https://api.deepseek.com",
            "AGENT_API_KEYS",
            {"price_schedule": "deepseek"},
        ),
        (
            "integrate.api.nvidia.com",
            "https://integrate.api.nvidia.com/v1",
            "NVIDIA_NIM_API_KEY",
            {},
        ),
    ]
    by_id = {m.model_id: m for m in models}
    assert (by_id["deepseek-flash"].kind, by_id["deepseek-flash"].price_out) == ("chat", 1.2)
    assert by_id["guard-a"].kind == by_id["guard-b"].kind == "moderation"
    role = {r.role: r for r in roles}
    assert role["default"].model_id == by_id["deepseek-flash"].id
    assert role["moderation"].model_id == by_id["guard-a"].id
    assert role["moderation"].fallback_ids == (by_id["guard-b"].id,)


async def test_catalog_not_overwritten_on_restart(tmp_path: Path) -> None:
    async with agent_services(_settings(tmp_path, agent_api_keys="k")):
        pass
    # 重啟時設定改了也不覆蓋：之後以 DB（/admin）為準
    async with agent_services(_settings(tmp_path, agent_api_keys="k", agent_model="other")):
        pass
    _, models, _ = await _catalog(tmp_path)
    assert [m.model_id for m in models if m.kind == "chat"] == ["deepseek-flash"]


def test_seed_names_differ_when_same_host(tmp_path: Path) -> None:
    # 聊天與審查用同一個端點時，供應商名稱（唯一）要分開
    settings = _settings(
        tmp_path,
        agent_base_url="https://integrate.api.nvidia.com/v1",
        moderation_base_url="https://integrate.api.nvidia.com/v1",
    )
    providers, roles = catalog_seed(settings)
    assert [p.name for p in providers] == [
        "integrate.api.nvidia.com",
        "integrate.api.nvidia.com（審查）",
    ]
    assert roles["moderation"][0][0] == "integrate.api.nvidia.com（審查）"
