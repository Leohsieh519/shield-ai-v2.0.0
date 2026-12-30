"""工具選擇評測（#233）：模型第一步有沒有用對工具。

改工具說明、系統提示、工具搜尋之前和之後各跑一次，結果貼在 PR。會打真實 API，所以不在 CI 跑。
送出的 system prompt 與工具清單和正式環境相同（順序也相同），但工具不會執行：只看第一步的決定。

用法：
    DEEPSEEK_API_KEYS=... uv run python tests/evals/tools/run.py
    DEEPSEEK_API_KEYS=... uv run python tests/evals/tools/run.py --kind ask --repeat 1

`--models` 一次比較多個模型（#283），用逗號分隔，最後印出每個模型的分數表（Markdown，可以直接貼在
PR 或 Issue）。`廠商:模型` 用內建廠商（`providers/vendors.py`）的 base URL、金鑰環境變數與適配器，
例如 `--models deepseek:deepseek-flash,qwen:qwen3-max`；沒寫廠商的模型用 `--base-url`、`--key-env`
（預設 DeepSeek，其他相容 OpenAI 格式的供應商也用這兩個指定）。

每題跑 `--repeat` 次（預設 3），**每次都通過**才算通過（pass^k）。題目分類：
use 該用、avoid 不該用、ask 該先問（`ask_user`）、missing 需要的工具不在、parallel 多個呼叫；
direct / look / deep 是「查多深」三級（#597）：直接回答、搜尋、載入 `deep-research`。
`holdout` 的題目預設不跑：調整說明時不看，最後確認才加 `--holdout`。

`--defer a,b` 把指定的工具當成延遲載入跑（#248）：工具清單和正式環境一樣改成
`always` 的工具 + `tool_search`。模型第一步呼叫 `tool_search` 時，用它的 `query` 在本機跑
`search()`，找得到題目期待的工具就算對（不打第二次 API）。
"""

import argparse
import asyncio
import functools
import getpass
import json
import os
import sys
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Collection, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

import aiohttp
from scoring import Call, Sample, grade, parse

from shield_ai.agent.ask_user import ASK_RULES, ask_user_tool
from shield_ai.agent.delegate import delegate_tool, load_agents
from shield_ai.agent.planner import Planner
from shield_ai.agent.prompts import UNTRUSTED_NOTICE, today_block
from shield_ai.agent.tool_search import (
    TOOL_SEARCH,
    deferred_of,
    offered,
    search,
    tool_search_tool,
)
from shield_ai.agent.use_skill import use_skill_tool
from shield_ai.app.container import SYSTEM_PROMPT
from shield_ai.app.settings import CONFIG_DIR
from shield_ai.inputs.attachments import Inputs
from shield_ai.memory.profile import Profile, profile_block
from shield_ai.memory.retrieval import context_block
from shield_ai.memory.store import StoredMemory
from shield_ai.memory.writes import TurnWrites
from shield_ai.providers.base import (
    ChatChunk,
    ChatProvider,
    ChatRequest,
    Effort,
    GenParams,
    Message,
    ProviderError,
    ToolSchema,
)
from shield_ai.providers.catalog import default_adapters
from shield_ai.providers.keypool import KeyPool
from shield_ai.providers.vendors import VENDORS
from shield_ai.skills import BUILTIN_DIR, load_skills
from shield_ai.storage.catalog import ProviderRecord
from shield_ai.tools.base import ToolContext, ToolResult, ToolSpec
from shield_ai.tools.registry import SKILL_TOOL_NAMES, ToolDeps, build_tools

SAMPLES = Path(__file__).with_name("samples.jsonl")
NOW = datetime(2026, 1, 1, tzinfo=UTC)
X: Any = None
"""這裡的工具不會執行，依賴都給 None。"""


def tool_deps() -> ToolDeps:
    """全部工具都設定好的情況，工具清單才會和正式環境相同。"""
    return ToolDeps(
        **dict.fromkeys(("http", "web", "moderator", "incognito", "violations"), X),
        **dict.fromkeys(("memory", "profiles", "lookup", "tasks", "booking"), X),
        inputs=Inputs(X),  # 沒有附件；`web_search` 會問網址是不是使用者貼的
        writes=TurnWrites(),  # 讀外部內容的工具執行前會標記這回合（`answers/` 真的會執行）
        read_source=X,
        images=lambda: [],
        exa_key="x",
        cwa_key="x",
        ncdr_proxy_url="x",
    )


def tools() -> list[ToolSpec]:
    """和 `app/container.py` 組出來的相同，再加上 Agent 迴圈的工具。"""
    built = build_tools(tool_deps())
    agents = load_agents(CONFIG_DIR / "agents", {t.name for t in built})
    return [*built, Planner().tool(), ask_user_tool(), delegate_tool(agents, _never)]


async def _never(args: Any, ctx: ToolContext) -> ToolResult:
    raise AssertionError("評測不執行工具")


TOOLS = tools()
SKILLS = tuple(load_skills(BUILTIN_DIR, SKILL_TOOL_NAMES))


def specs(defer: Collection[str] = ()) -> list[ToolSpec]:
    """`defer` 裡的工具改成延遲載入，其他照原樣。"""
    return [replace(t, loading="deferred") if t.name in defer else t for t in TOOLS]


def deferred(defer: Collection[str], disabled: Collection[str] = ()) -> list[ToolSpec]:
    """這次當成延遲載入、而且看得到的工具。"""
    tools_ = specs(defer)
    return deferred_of(tools_, {t.name for t in tools_} - set(disabled))


def schemas(defer: Collection[str] = (), disabled: Collection[str] = ()) -> tuple[ToolSchema, ...]:
    """第一步送給模型的工具清單：和 `AgentLoop` 用同一個 `offered`（#248）。"""
    tools_ = specs(defer)
    visible = {t.name for t in tools_} - set(disabled)
    later = deferred_of(tools_, visible)
    finder = tool_search_tool(later, _never) if later else None
    shown = offered(tools_, visible, finder, (), [use_skill_tool(SKILLS, _never)])
    return tuple(
        ToolSchema(t.name, t.prompt, t.args_model.model_json_schema()) for t in shown.values()
    )


def system(now: datetime) -> str:
    """和 `AgentLoop` 組出來的相同：固定的 system prompt、提問規則、不可信內容的說明、今天。"""
    return f"{SYSTEM_PROMPT}\n\n{ASK_RULES}\n\n{UNTRUSTED_NOTICE}\n\n{today_block(now)}"


def messages(sample: Sample, now: datetime | None = None) -> tuple[Message, ...]:
    """和 `AgentLoop.run_turn` 相同的順序：system、`/設定`、記憶、之前的對話、這次的問題。"""
    out = [Message("system", system(now or datetime.now(UTC)))]
    if sample.city and (block := profile_block(Profile(city=sample.city))):
        out.append(Message("system", block))
    if sample.memory:
        found = [
            StoredMemory(i, m, "fact", "anywhere", 0.5, 0, None, NOW)
            for i, m in enumerate(sample.memory, 1)
        ]
        out.append(Message("system", context_block(found)))
    for q, a in sample.earlier:
        out += [Message("user", q), Message("assistant", a)]
    out.append(Message("user", sample.text))
    return tuple(out)


@dataclass(frozen=True, slots=True)
class Target:
    """要評測的一個模型（`--models` 的一項，#283）。"""

    label: str
    """`--models` 裡原本寫的字，分數表用。"""
    model: str
    base_url: str
    key_env: str
    adapter: str = "openai_chat"


def targets(models: str, base_url: str, key_env: str) -> list[Target]:
    """`--models`：逗號分隔。`廠商:模型` 用內建廠商的設定；沒寫廠商（或冒號前不是內建廠商，
    例如模型 ID 本身有冒號）的用 `base_url`、`key_env`。"""
    vendors = {v.name: v for v in VENDORS}
    out = []
    for item in (m.strip() for m in models.split(",")):
        vendor, sep, model = item.partition(":")
        if sep and vendor in vendors:
            v = vendors[vendor]
            out.append(Target(item, model, v.base_url, v.key_env, v.adapter or "openai_chat"))
        elif item:
            out.append(Target(item, item, base_url, key_env))
    return out


def secret(env: str) -> str:
    """環境變數的第一把金鑰；沒設定時在終端機裡用隱藏輸入問，不能問就是空的。"""
    key = os.environ.get(env, "").split(",")[0].strip()
    if not key and sys.stdin.isatty():
        key = getpass.getpass(f"貼上 {env} 的金鑰（不會顯示），按 Enter：").strip()
    return key


def api_keys(targets_: Sequence[Target]) -> dict[str, str] | None:
    """每個金鑰環境變數的第一把金鑰；有缺的就印出來並回傳 None。"""
    keys = {env: secret(env) for env in dict.fromkeys(t.key_env for t in targets_)}
    if missing := sorted(env for env, key in keys.items() if not key):
        print(f"請設定 {', '.join(missing)}", file=sys.stderr)
        return None
    return keys


RETRY_WAITS = (5, 15, 30, 60)
"""供應商太忙時依序等幾秒再試；評測量的是模型的選擇，不是當時忙不忙。"""


_QUEUES: dict[str, KeyPool] = {}


def slot(target: Target, key: str) -> AbstractAsyncContextManager[None]:
    """和正式環境一樣的同時上限；同一個廠商的受測模型和評審算在一起（#617）。"""
    name = target.label.partition(":")[0]
    if name not in _QUEUES:
        limit = next((v.key_parallel for v in VENDORS if v.name == name), None)
        _QUEUES[name] = KeyPool([key], name=name, parallel=limit)
    return _QUEUES[name].slot(key)


class Patient:
    """還沒收到任何內容就失敗、而且可以重試（429、5xx、斷線）時，等一下再試。"""

    def __init__(
        self,
        inner: ChatProvider,
        slot: Callable[[], AbstractAsyncContextManager[None]] = nullcontext,
    ) -> None:
        self._inner = inner
        self._slot = slot

    async def stream(self, request: ChatRequest) -> AsyncIterator[ChatChunk]:
        for wait in (*RETRY_WAITS, None):
            started = False
            try:
                async with self._slot():
                    async for chunk in self._inner.stream(request):
                        started = True
                        yield chunk
                return
            except ProviderError as exc:
                if started or not exc.retryable or wait is None:
                    raise
            await asyncio.sleep(wait)


def provider(http: aiohttp.ClientSession, target: Target, key: str) -> ChatProvider:
    """和正式環境一樣用 `default_adapters` 建立（同一套適配器），太忙時會重試。"""
    name = target.label.partition(":")[0]  # 廠商名稱：輸出上限等設定照廠商
    record = ProviderRecord(0, name, target.adapter, target.base_url, None, True, {})
    return Patient(
        default_adapters(http)[target.adapter](record, key), functools.partial(slot, target, key)
    )


def table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> str:
    """Markdown 表格，可以直接貼在 PR 或 Issue。"""
    lines = [headers, ["---"] * len(headers), *rows]
    return "\n".join("| " + " | ".join(str(c) for c in line) + " |" for line in lines)


@dataclass(frozen=True, slots=True)
class Attempt:
    failure: str | None
    calls: tuple[Call, ...]
    seconds: float
    tokens_in: int
    tokens_out: int


async def attempt(
    provider: ChatProvider, model: str, effort: Effort, sample: Sample, defer: Sequence[str]
) -> Attempt:
    request = ChatRequest(
        model=model,
        messages=messages(sample),
        tools=schemas(defer, sample.disabled),
        tool_choice="auto",
        params=GenParams(reasoning_effort=effort),
    )
    names: dict[int, str] = {}
    args: dict[int, str] = defaultdict(str)
    text: list[str] = []
    tokens_in = tokens_out = 0
    start = time.monotonic()
    try:
        async for chunk in provider.stream(request):
            text.append(chunk.text_delta or "")
            if (d := chunk.tool_call_delta) is not None:
                if d.name:
                    names[d.index] = d.name
                args[d.index] += d.arguments_delta
            if chunk.usage is not None:
                tokens_in, tokens_out = chunk.usage.input_tokens, chunk.usage.output_tokens
    except ProviderError as exc:
        return Attempt(f"API 錯誤：{exc}", (), time.monotonic() - start, 0, 0)
    seconds = time.monotonic() - start
    calls = []
    for i, name in names.items():
        try:
            parsed = json.loads(args[i] or "{}")
        except json.JSONDecodeError:
            parsed = {}
        args_ = parsed if isinstance(parsed, dict) else {}
        found: tuple[str, ...] = ()
        if name == TOOL_SEARCH:
            later = deferred(defer, sample.disabled)
            found = tuple(t.name for t in search(later, str(args_.get("query") or "")))
        calls.append(Call(name, args_, found))
    failure = grade(sample, calls, "".join(text))
    return Attempt(failure, tuple(calls), seconds, tokens_in, tokens_out)


KINDS = ("use", "avoid", "ask", "missing", "parallel", "direct", "look", "deep")


async def evaluate_model(
    args: argparse.Namespace, target: Target, key: str, samples: Sequence[Sample]
) -> list[object]:
    """跑一個模型、印出每題結果，回傳分數表的一列。"""
    gate = asyncio.Semaphore(args.concurrency)
    async with aiohttp.ClientSession() as http:
        chat = provider(http, target, key)
        done = 0

        async def one(sample: Sample) -> Attempt:
            nonlocal done
            async with gate:
                result = await attempt(chat, target.model, args.effort, sample, args.defer)
            done += 1
            if done % 20 == 0:
                print(f"{target.label}：{done}/{len(samples) * args.repeat}", file=sys.stderr)
            return result

        runs = await asyncio.gather(*(one(s) for s in samples for _ in range(args.repeat)))
    by_sample = [runs[i * args.repeat : (i + 1) * args.repeat] for i in range(len(samples))]
    passed: dict[str, list[bool]] = defaultdict(list)
    print(f"\n## {target.label}\n")
    for sample, tries in zip(samples, by_sample, strict=True):
        ok = all(t.failure is None for t in tries)
        passed[sample.kind].append(ok)
        used = " / ".join(",".join(c.name for c in t.calls) or "（直接回答）" for t in tries)
        reasons = sorted({t.failure for t in tries if t.failure})
        why = "　" + "；".join(reasons) if reasons else ""
        print(f"{'  ' if ok else '✗ '}{sample.id:24} {used}{why}")
    flat = [t for tries in by_sample for t in tries]
    print(f"\n模型：{target.label}　思考強度：{args.effort}　每題 {args.repeat} 次（全部通過才算）")
    later = ", ".join(t.name for t in deferred(args.defer))
    print(f"延遲載入：{later or '（沒有，全部一開始就提供）'}")
    for kind in KINDS:
        if results := passed.get(kind):
            print(f"{kind:9} {sum(results)}/{len(results)}")
    total = [ok for results in passed.values() for ok in results]
    print(f"{'total':9} {sum(total)}/{len(total)}")
    once = sum(t.failure is None for t in flat)
    errors = sum(bool(t.failure and t.failure.startswith("API 錯誤")) for t in flat)
    print(f"單次通過率：{once}/{len(flat)}　API 錯誤：{errors}")
    n = len(flat)
    seconds = sum(t.seconds for t in flat) / n
    print(
        f"平均：{seconds:.1f} 秒、"
        f"{sum(len(t.calls) for t in flat) / n:.2f} 個工具呼叫、"
        f"輸入 {sum(t.tokens_in for t in flat) // n} / "
        f"輸出 {sum(t.tokens_out for t in flat) // n} token"
    )
    scores = [f"{sum(r)}/{len(r)}" if (r := passed.get(k)) else "-" for k in KINDS]
    return [
        target.label,
        *scores,
        f"{sum(total)}/{len(total)}",
        f"{once}/{n}",
        errors,
        f"{seconds:.1f}",
    ]


async def evaluate(args: argparse.Namespace, keys: dict[str, str]) -> int:
    samples = [parse(json.loads(line)) for line in SAMPLES.read_text("utf-8").splitlines() if line]
    samples = [
        s
        for s in samples
        if (args.holdout or not s.holdout) and (not args.kind or s.kind in args.kind)
    ]
    rows = [await evaluate_model(args, t, keys[t.key_env], samples) for t in args.targets]
    headers = ["模型", *KINDS, "total", "單次通過", "API 錯誤", "平均秒數"]
    print(f"\n## 各模型比較（每題 {args.repeat} 次全部通過才算）\n")
    print(table(headers, rows))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--models",
        "--model",
        default="deepseek-flash",
        help="要比較的模型，用逗號分隔；`廠商:模型` 用內建廠商的設定（例如 qwen:qwen3-max）",
    )
    parser.add_argument("--base-url", default="https://api.deepseek.com")
    parser.add_argument("--key-env", default="DEEPSEEK_API_KEYS")
    parser.add_argument("--effort", default="high", choices=get_args(Effort))
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--kind", nargs="+", choices=KINDS, help="只跑這幾類（空格分隔）")
    parser.add_argument("--holdout", action="store_true", help="也跑保留題")
    parser.add_argument(
        "--defer",
        default="",
        help="當成延遲載入的工具，用逗號分隔（例如 discord_lookup,image_edit）",
    )
    args = parser.parse_args()
    args.defer = [n.strip() for n in args.defer.split(",") if n.strip()]
    unknown = sorted(set(args.defer) - {t.name for t in TOOLS})
    if unknown:
        print(f"沒有這些工具：{', '.join(unknown)}", file=sys.stderr)
        return 2
    args.targets = targets(args.models, args.base_url, args.key_env)
    if (keys := api_keys(args.targets)) is None:
        return 2
    return asyncio.run(evaluate(args, keys))


if __name__ == "__main__":
    sys.exit(main())
