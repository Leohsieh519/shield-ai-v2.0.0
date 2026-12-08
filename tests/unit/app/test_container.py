import secrets
from pathlib import Path

from shield_ai.app.container import agent_services
from shield_ai.app.settings import Settings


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


async def test_moderation_only_with_nim_key(tmp_path: Path) -> None:
    async with agent_services(_settings(tmp_path, agent_api_keys="k")) as services:
        assert services is not None and services.agent._moderator is None
    settings = _settings(
        tmp_path,
        agent_api_keys="k",
        nvidia_nim_api_key="nim",
        moderation_models=["guard-a", "guard-b"],
    )
    async with agent_services(settings) as services:
        assert services is not None and services.agent._moderator is not None
        assert [p.name for p in services.agent._moderator._providers] == ["guard-a", "guard-b"]
