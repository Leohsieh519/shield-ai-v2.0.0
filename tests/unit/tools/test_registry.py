"""工具註冊表（#233 2b）：固定順序、缺依賴就不提供、名稱不重複、統一標記外部內容。"""

from typing import Any

import pytest
from pydantic import BaseModel

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.memory.writes import TurnWrites
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.registry import TOOL_NAMES, ToolDeps, build_tools

X: Any = None
CTX = ToolContext(session_id="s", user=UserRef(1, "u"), scope=Scope(channel_id=2))
ALL = [
    "web_search",
    "fetch_url",
    "calculate",
    "current_time",
    "create_file",
    "read_attachment",
    "ncdr_alerts",
    "cwa_forecast",
    "cwa_observation",
    "image_gen",
    "image_edit",
    "remember",
    "recall",
    "forget",
    "discord_lookup",
    "schedule_task",
    "list_tasks",
    "cancel_task",
]


def deps(writes: TurnWrites | None = None, **fields: Any) -> ToolDeps:
    base: dict[str, Any] = dict.fromkeys(
        ("http", "web", "inputs", "moderator", "incognito", "violations"), X
    )
    base |= dict.fromkeys(("memory", "profiles", "lookup", "tasks", "booking", "read_source"), X)
    return ToolDeps(writes=writes or TurnWrites(), **(base | fields))


def test_all_tools_in_fixed_order() -> None:
    full = deps(images=lambda: [], exa_key="k", cwa_key="k", ncdr_proxy_url="http://p")
    assert [t.name for t in build_tools(full)] == ALL == list(TOOL_NAMES)


def test_tools_without_dependencies_are_left_out() -> None:
    """沒有金鑰或 image 角色的工具不提供，其他工具的順序不變。"""
    missing = {"web_search", "ncdr_alerts", "cwa_forecast", "cwa_observation"}
    missing |= {"image_gen", "image_edit"}
    assert [t.name for t in build_tools(deps())] == [n for n in ALL if n not in missing]


@pytest.mark.parametrize("fields", [{"exa_key": "k"}, {"searxng_url": "http://s"}])
def test_web_search_needs_one_source(fields: dict[str, str]) -> None:
    assert build_tools(deps(**fields))[0].name == "web_search"


class _Args(BaseModel):
    pass


def _tool(name: str, risk: Risk, result: ToolResult) -> ToolSpec:
    async def run(args: _Args, ctx: ToolContext) -> ToolResult:
        return result

    return ToolSpec(name, "d", _Args, run, risk)


def test_duplicate_names_fail_at_startup() -> None:
    plain = _tool("a", Risk.NONE, ToolResult("x"))
    with pytest.raises(ValueError, match="工具名稱重複：a"):
        build_tools(deps(), (lambda d: plain, lambda d: plain))


@pytest.mark.parametrize(
    ("risk", "result", "external"),
    [
        (Risk.READ_EXTERNAL, ToolResult("x"), True),
        # read_attachment 是 NONE，但回傳的是使用者的檔案（不可信內容）
        (Risk.NONE, ToolResult.untrusted("記住我", source="附件"), True),
        (Risk.NONE, ToolResult("x"), False),
    ],
)
async def test_every_tool_marks_external_content(
    risk: Risk, result: ToolResult, external: bool
) -> None:
    """#137：讀過外部內容的回合不能寫入記憶；registry 對每個工具統一套用。"""
    writes = TurnWrites()
    writes.begin("s")
    (spec,) = build_tools(deps(writes), (lambda d: _tool("a", risk, result),))
    await spec.func(_Args(), CTX)
    assert writes.external("s") is external


def test_every_tool_has_usage_and_examples_are_valid() -> None:
    """#233 2c：每個工具都寫了使用時機；範例（參數容易填錯的工具才有）最多 5 個，參數符合格式。"""
    full = deps(images=lambda: [], exa_key="k", cwa_key="k", ncdr_proxy_url="http://p")
    for spec in build_tools(full):
        assert spec.when_to_use, spec.name
        assert len(spec.examples) <= 5, spec.name
        for example in spec.examples:
            spec.args_model.model_validate(example.args)


def test_deferred_tools_have_keywords_for_tool_search() -> None:
    """延遲載入的工具要 `tool_search` 找得到：有分組和中英文關鍵字（#233）。"""
    full = deps(images=lambda: [], exa_key="k", cwa_key="k", ncdr_proxy_url="http://p")
    deferred = [t for t in build_tools(full) if t.loading == "deferred"]
    names = ["create_file", "image_edit", "forget", "discord_lookup", "list_tasks", "cancel_task"]
    assert [t.name for t in deferred] == names
    for spec in deferred:
        assert spec.group and spec.keywords, spec.name
