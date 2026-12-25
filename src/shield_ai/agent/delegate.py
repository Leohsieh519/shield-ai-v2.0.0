"""子 Agent 宣告與 delegate 工具（01 §5.6、#288）。"""

from collections.abc import Collection, Mapping
from pathlib import Path

import structlog
import yaml
from pydantic import BaseModel, ConfigDict, Field

from shield_ai.tools.base import Risk, ToolFunc, ToolSpec

log = structlog.get_logger(__name__)
DELEGATE = "delegate"
TIMEOUT_S = 900.0
"""一次委派的時限；到了就整份失敗。查得仔細比快重要（#597）。"""
WRAP_UP_S = 600.0
"""子 Agent 做到這麼久就不再用工具，用查到的資料寫結論；要比時限早，才來得及寫完（#581）。"""
MAX_RESULT_CHARS = 8000
"""子 Agent 的結論最多取這麼多字，避免主回合的 context 被塞滿。"""


class AgentSpec(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, str_min_length=1
    )

    name: str
    description: str
    model: str
    tools: list[str]
    max_steps: int = Field(gt=0)


def load_agents(directory: Path, registered: Collection[str]) -> dict[str, AgentSpec]:
    """啟動時讀一次。單一宣告無效不影響其他 Agent，不記錄 YAML 原文。"""
    agents = {}
    for path in sorted(directory.glob("*.yaml")):
        try:
            spec = AgentSpec.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
            if spec.name != path.stem or not set(spec.tools).issubset(registered):
                raise ValueError
        except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
            log.warning("invalid_agent", file=path.name, error=type(exc).__name__)
            continue
        agents[spec.name] = spec
    return agents


class DelegateArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, str_min_length=1)

    agent: str
    task: str


def delegate_tool(agents: Mapping[str, AgentSpec], run: ToolFunc) -> ToolSpec:
    choices = "\n".join(f"{a.name}: {a.description}" for a in agents.values())
    return ToolSpec(
        name=DELEGATE,
        description=f"Delegate a self-contained task. Available agents:\n{choices}",
        args_model=DelegateArgs,
        func=run,
        risk=Risk.NONE,
        flag="tools.delegate",
        parallel_safe=True,
        timeout_s=TIMEOUT_S,
    )
