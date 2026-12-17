"""評測送給模型的東西要和正式環境逐字相同，結果才有參考價值（#248）。不打真實 API。"""

import importlib.util
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from shield_ai.agent.inbound import InboundMessage, Scope, UserRef
from shield_ai.agent.loop import AgentLoop
from shield_ai.agent.planner import Planner
from shield_ai.app.container import SYSTEM_PROMPT
from shield_ai.providers.base import ChatChunk, ChatRequest, Usage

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
    loop = AgentLoop(
        provider,
        model="m",
        tools=[t for t in run.specs(defer) if t.name not in ("plan", "ask_user")],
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


def test_disabled_tools_are_not_offered_or_searchable() -> None:
    later = [t.name for t in run.deferred((), disabled=("discord_lookup",))]
    assert "discord_lookup" not in later and "forget" in later
    everything = [t.name for t in run.TOOLS if t.loading == "deferred"]
    names = [t.name for t in run.schemas((), disabled=everything)]
    assert "tool_search" not in names  # 延遲載入的工具都拿掉時不提供 tool_search
