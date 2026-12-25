"""評測送給模型的東西要和正式環境逐字相同，結果才有參考價值（#248）。不打真實 API。"""

import asyncio
import functools
import importlib.util
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from shield_ai.agent.delegate import load_agents
from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.agent.loop import AgentLoop
from shield_ai.agent.planner import Planner
from shield_ai.app.container import SYSTEM_PROMPT
from shield_ai.app.settings import CONFIG_DIR
from shield_ai.providers.base import ChatChunk, ChatRequest, ProviderError, Usage
from shield_ai.providers.router import Router

NOW = datetime(2026, 12, 17, 3, tzinfo=UTC)


def _load_run() -> ModuleType:
    # tests/evals/memory 也有 run.py：用路徑載入、換個名字，免得拿到別的模組
    path = Path(__file__).with_name("run.py")
    spec = importlib.util.spec_from_file_location("tool_eval_run", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


run = _load_run()


class Capture:
    def __init__(self) -> None:
        self.requests: list[ChatRequest] = []

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        self.requests.append(request)
        yield ChatChunk(text_delta="好")
        yield ChatChunk(usage=Usage(1, 1), finish_reason="stop")


async def _first_request(defer: tuple[str, ...]) -> ChatRequest:
    provider = Capture()
    specs = run.specs(defer)
    loop = AgentLoop(
        provider,
        model="m",
        tools=[t for t in specs if t.name not in ("plan", "ask_user", "delegate")],
        agents=list(load_agents(CONFIG_DIR / "agents", {t.name for t in specs}).values()),
        agent_router=lambda role: Router.fixed(provider, "m", "m"),
        skills=run.SKILLS,
        system_prompt=SYSTEM_PROMPT,
        planner=Planner(),
        sessions=object(),  # type: ignore[arg-type]  # 只在提問時用到
        clock=lambda: NOW,
    )
    inbound = InboundMessage("discord", UserRef(1, "u"), Scope(channel_id=2), "你好")
    _: list[Any] = [e async for e in loop.run_turn(inbound, session_id="s")]
    return provider.requests[0]


@pytest.mark.parametrize("defer", [(), ("discord_lookup", "image_edit", "forget")])
async def test_eval_sends_the_same_tools_and_system_prompt(defer: tuple[str, ...]) -> None:
    request = await _first_request(defer)
    assert request.tools == run.schemas(defer)
    assert request.messages[0].content == run.system(NOW)
    names = [t.name for t in request.tools]
    later = {t.name for t in run.deferred(defer)}
    assert names[-1] == "tool_search" and not later & set(names)
    assert set(defer) <= later
    assert {"use_skill", "delegate"} <= set(names)


def test_disabled_tools_are_not_offered_or_searchable() -> None:
    later = [t.name for t in run.deferred((), disabled=("discord_lookup",))]
    assert "discord_lookup" not in later and "forget" in later
    everything = [t.name for t in run.TOOLS if t.loading == "deferred"]
    names = [t.name for t in run.schemas((), disabled=everything)]
    assert "tool_search" not in names  # 延遲載入的工具都拿掉時不提供 tool_search


def test_models_use_builtin_vendor_settings():
    """`--models`（#283）：`廠商:模型` 用內建廠商；其他的用 `--base-url`、`--key-env`。"""
    found = run.targets(
        "deepseek-flash, qwen:qwen3-max,openrouter:meta/llama:free,,x:y",
        "https://custom.example/v1",
        "CUSTOM_API_KEYS",
    )
    assert [(t.model, t.base_url, t.key_env, t.adapter) for t in found] == [
        ("deepseek-flash", "https://custom.example/v1", "CUSTOM_API_KEYS", "openai_chat"),
        (
            "qwen3-max",
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "QWEN_API_KEYS",
            "openai_chat",
        ),
        ("meta/llama:free", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEYS", "openai_chat"),
        ("x:y", "https://custom.example/v1", "CUSTOM_API_KEYS", "openai_chat"),
    ]
    assert run.targets("anthropic:claude-x", "", "")[0].adapter == "anthropic"


def test_missing_keys_are_reported(monkeypatch, capsys):
    monkeypatch.setenv("QWEN_API_KEYS", " k1 ,k2")
    monkeypatch.delenv("ZAI_API_KEYS", raising=False)
    both = run.targets("qwen:a,glm:b", "", "")
    assert run.api_keys(both) is None
    assert "ZAI_API_KEYS" in capsys.readouterr().err
    assert run.api_keys(both[:1]) == {"QWEN_API_KEYS": "k1"}


async def test_busy_provider_is_retried_but_not_after_output(monkeypatch):
    waits: list[float] = []

    async def no_wait(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(run.asyncio, "sleep", no_wait)

    class Busy:
        def __init__(self, failures: int, *, late: bool = False) -> None:
            self.failures, self.late = failures, late

        async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
            if self.late or not self.failures:
                yield ChatChunk(text_delta="好")
            if self.failures:
                self.failures -= 1
                raise ProviderError("busy", status=429, retryable=True)

    request = ChatRequest(model="m", messages=())
    assert len([c async for c in run.Patient(Busy(2)).stream(request)]) == 1
    assert waits == [5, 15]
    for broken in (Busy(9), Busy(1, late=True)):
        with pytest.raises(ProviderError):
            _ = [c async for c in run.Patient(broken).stream(request)]


async def test_evals_queue_like_the_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    # 受測模型和評審用同一家時也算在一起，不會超過供應商的上限（#617）
    monkeypatch.setattr(run, "_QUEUES", {})
    writer, critic = run.targets("aither:aither-nova,aither:aither-titan", "", "")
    now = peak = 0

    class Slow:
        async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
            nonlocal now, peak
            now += 1
            peak = max(peak, now)
            await asyncio.sleep(0.005)
            now -= 1
            yield ChatChunk(text_delta="好")

    async def ask(target: Any) -> None:
        chat = run.Patient(Slow(), functools.partial(run.slot, target, "k"))
        assert [c async for c in chat.stream(ChatRequest(model="m", messages=()))]

    await asyncio.gather(*(ask(t) for t in (writer, critic) for _ in range(5)))
    assert peak == 3


def test_comparison_table_is_markdown():
    assert run.table(["模型", "total"], [["a", "1/2"]]) == (
        "| 模型 | total |\n| --- | --- |\n| a | 1/2 |"
    )
