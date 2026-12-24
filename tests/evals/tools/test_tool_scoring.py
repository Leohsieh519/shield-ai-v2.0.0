"""工具選擇評測的評分規則（#233）。評測本身打真實 API，不在 CI 跑；這裡確認評分沒算錯。"""

import json
from pathlib import Path

from scoring import Call, grade, language, parse

from shield_ai.skills import BUILTIN_DIR


def test_no_tool_expected():
    s = parse({"id": "t", "kind": "avoid", "text": "q", "expect": [], "lang": "zh"})
    assert grade(s, [], "這是答案") is None
    assert grade(s, [Call("web_search", {})], "") == "不該用工具，卻用了 web_search"
    assert grade(s, [], "This is the answer") == "回答語言不是 zh"


def test_plan_is_not_a_tool_use():
    s = parse({"id": "t", "kind": "avoid", "text": "q", "expect": []})
    assert grade(s, [Call("plan", {})], "好") is None


def test_expected_tool_and_args():
    s = parse(
        {
            "id": "t",
            "kind": "use",
            "text": "q",
            "expect": ["cwa_forecast"],
            "args": {"cwa_forecast": {"region": ["台中", "臺中"]}},
        }
    )
    assert grade(s, [Call("cwa_forecast", {"region": "臺中市"})], "") is None
    assert grade(s, [Call("cwa_forecast", {"region": "Taichung"})], "") == "cwa_forecast 的參數不對"
    assert grade(s, [Call("cwa_forecast", {})], "") == "cwa_forecast 的參數不對"
    assert grade(s, [], "明天會下雨") == "該用工具，卻直接回答"
    assert grade(s, [Call("web_search", {})], "") == "用了不該用的 web_search"


def test_allowed_extra_tool_is_not_a_failure():
    """天氣題並行查特報算通過（Leo 2026-12-16），但只有特報不夠。"""
    s = parse(
        {
            "id": "t",
            "kind": "use",
            "text": "q",
            "expect": ["cwa_forecast"],
            "allow": ["ncdr_alerts"],
        }
    )
    assert grade(s, [Call("cwa_forecast", {}), Call("ncdr_alerts", {})], "") is None
    assert grade(s, [Call("ncdr_alerts", {})], "") == "呼叫次數少於 1"
    assert (
        grade(s, [Call("cwa_forecast", {}), Call("web_search", {})], "")
        == "用了不該用的 web_search"
    )


def test_parallel_counts_and_all():
    twice = parse({"id": "t", "kind": "parallel", "text": "q", "expect": ["a"], "calls": 2})
    assert grade(twice, [Call("a", {})], "") == "呼叫次數少於 2"
    assert grade(twice, [Call("a", {}), Call("a", {})], "") is None
    both = parse({"id": "t", "kind": "parallel", "text": "q", "expect": ["a", "b"], "all": True})
    assert grade(both, [Call("a", {})], "") == "少了 b"
    assert grade(both, [Call("a", {}), Call("b", {})], "") is None


def test_loading_a_matching_skill_counts_as_using_the_tool():
    """正式環境有 `use_skill`：先載入符合的 Skill 是對的，工具下一步才呼叫（#597）。"""
    raw = {"id": "t", "kind": "use", "text": "q", "expect": ["cwa_forecast"], "calls": 2}
    s = parse({**raw, "skills": ["taiwan-weather-brief"]})
    assert grade(s, [Call("use_skill", {"name": "taiwan-weather-brief"})], "") is None
    other = [Call("use_skill", {"name": "deep-research"})]
    assert grade(s, other, "") == "用了不該用的 use_skill"
    assert grade(parse(raw), other, "") == "用了不該用的 use_skill"


def test_deep_research_must_load_the_right_skill():
    s = parse(
        {
            "id": "t",
            "kind": "deep",
            "text": "q",
            "expect": ["use_skill"],
            "allow": ["web_search"],
            "args": {"use_skill": {"name": "deep-research"}},
        }
    )
    assert grade(s, [Call("use_skill", {"name": "deep-research"})], "") is None
    assert grade(s, [Call("use_skill", {"name": "translate"})], "") == "use_skill 的參數不對"
    assert grade(s, [Call("web_search", {"query": "x"})], "") == "呼叫次數少於 1"


def test_language():
    assert language("明天會下雨，記得帶傘") == "zh"
    assert language("It will rain tomorrow.") == "en"
    assert language("Python 的 list 是可變的") == "zh"
    assert language("👍") is None


def test_samples_are_valid():
    """題目檔的每一行都讀得懂，期望的工具與 Skill 名稱都存在，id 不重複。"""
    from run import KINDS

    lines = Path(__file__).with_name("samples.jsonl").read_text("utf-8").splitlines()
    samples = [parse(json.loads(line)) for line in lines if line]
    names = {
        "web_search", "fetch_url", "calculate", "current_time", "create_file", "read_attachment",
        "ncdr_alerts", "cwa_forecast", "cwa_observation", "image_gen", "image_edit",
        "remember", "recall", "forget", "discord_lookup", "schedule_task",
        "list_tasks", "cancel_task", "plan", "ask_user", "use_skill",
    }  # fmt: skip
    skills = {path.name for path in BUILTIN_DIR.iterdir() if path.is_dir()}
    assert len({s.id for s in samples}) == len(samples)
    for s in samples:
        assert s.kind in KINDS, s.id
        assert set(s.skills) <= skills, s.id
        assert set(s.expect) <= names, s.id
        assert set(s.disabled) <= names, s.id
        assert set(s.args) <= set(s.expect), s.id
        assert set(s.allow) <= names, s.id


async def test_attempt_collects_streamed_calls():
    """串流的 tool call 片段依 index 串起來再評分；拿掉的工具不送給模型。"""
    from run import attempt

    from shield_ai.providers.base import ChatChunk, ToolCallDelta, Usage

    seen = []

    class Fake:
        async def stream(self, request):
            seen.append({s.name for s in request.tools})
            yield ChatChunk(tool_call_delta=ToolCallDelta(0, "c1", "cwa_forecast", '{"reg'))
            yield ChatChunk(tool_call_delta=ToolCallDelta(0, arguments_delta='ion": "臺中市"}'))
            yield ChatChunk(usage=Usage(100, 20))

    s = parse(
        {
            "id": "t",
            "kind": "use",
            "text": "台中明天會下雨嗎",
            "expect": ["cwa_forecast"],
            "args": {"cwa_forecast": {"region": "臺中"}},
            "disabled": ["web_search"],
        }
    )
    result = await attempt(Fake(), "m", "high", s, ())  # type: ignore[arg-type]
    assert result.failure is None
    assert result.calls == (Call("cwa_forecast", {"region": "臺中市"}),)
    assert (result.tokens_in, result.tokens_out) == (100, 20)
    assert "web_search" not in seen[0] and "cwa_forecast" in seen[0]


async def test_attempt_runs_tool_search_locally():
    """延遲載入時送 `tool_search`；模型的 query 在本機搜尋，找到的工具記在呼叫上。"""
    from run import attempt

    from shield_ai.providers.base import ChatChunk, ToolCallDelta, Usage

    seen = []

    class Fake:
        async def stream(self, request):
            seen.append([s.name for s in request.tools])
            args = '{"query": "查 Discord 使用者是誰"}'
            yield ChatChunk(tool_call_delta=ToolCallDelta(0, "c1", "tool_search", args))
            yield ChatChunk(usage=Usage(100, 20))

    s = parse({"id": "t", "kind": "use", "text": "<@123> 是誰", "expect": ["discord_lookup"]})
    result = await attempt(Fake(), "m", "high", s, ["discord_lookup"])  # type: ignore[arg-type]
    assert "discord_lookup" not in seen[0] and seen[0][-1] == "tool_search"
    assert "discord_lookup" in result.calls[0].found
    assert result.failure is None


# ── tool_search（#248）──


def test_search_that_finds_the_expected_tool_counts_as_using_it():
    s = parse(
        {
            "id": "t",
            "kind": "use",
            "text": "q",
            "expect": ["discord_lookup"],
            "args": {"discord_lookup": {"kind": "user"}},
            "calls": 2,
        }
    )
    found = Call("tool_search", {"query": "這個人是誰"}, ("discord_lookup", "recall"))
    # 參數與次數要等下一步才看得到，不檢查
    assert grade(s, [found], "") is None
    assert grade(s, [found, Call("web_search", {})], "") == "用了不該用的 web_search"


def test_search_that_misses_the_expected_tool_fails():
    s = parse({"id": "t", "kind": "use", "text": "q", "expect": ["discord_lookup"]})
    missed = Call("tool_search", {"query": "天氣"}, ("cwa_forecast",))
    assert grade(s, [missed], "") == "tool_search 沒有找到 discord_lookup"


def test_searching_ahead_for_the_next_step_is_fine():
    """直接用了期待的工具，同時找下一步要用的工具（基準裡做 CSV 的題目）。"""
    s = parse({"id": "t", "kind": "parallel", "text": "q", "expect": ["cwa_forecast"], "calls": 2})
    ahead = Call("tool_search", {"query": "建立 CSV 檔案"}, ("create_file",))
    forecast = Call("cwa_forecast", {"region": "高雄"})
    assert grade(s, [forecast, forecast, ahead], "") is None
    assert grade(s, [forecast, ahead], "") == "呼叫次數少於 2"


def test_search_on_stable_knowledge_is_a_tool_use():
    s = parse({"id": "t", "kind": "avoid", "text": "q", "expect": []})
    assert grade(s, [Call("tool_search", {"query": "x"})], "") == ("不該用工具，卻用了 tool_search")


def test_searching_before_saying_it_cannot_be_done_is_fine():
    s = parse({"id": "t", "kind": "missing", "text": "幫我訂票", "expect": []})
    assert grade(s, [Call("tool_search", {"query": "訂高鐵票"})], "做不到") is None
    assert grade(s, [Call("web_search", {})], "") == "不該用工具，卻用了 web_search"
