"""工具選擇評測（#233）：模型第一步有沒有用對工具。

改工具說明、系統提示、工具搜尋之前和之後各跑一次，結果貼在 PR。會打真實 API，所以不在 CI 跑。
送出的 system prompt 與工具清單和正式環境相同（順序也相同），但工具不會執行：只看第一步的決定。

用法：
    DEEPSEEK_API_KEYS=... uv run python tests/evals/tools/run.py
    DEEPSEEK_API_KEYS=... uv run python tests/evals/tools/run.py --kind ask --repeat 1

其他相容 OpenAI 格式的供應商用 `--base-url`、`--model`、`--key-env` 指定。

每題跑 `--repeat` 次（預設 3），**每次都通過**才算通過（pass^k）。題目分五類：
use 該用、avoid 不該用、ask 該先問（`ask_user`）、missing 需要的工具不在、parallel 多個呼叫。
`holdout` 的題目預設不跑：調整說明時不看，最後確認才加 `--holdout`。
"""

import argparse
import asyncio
import json
import os
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

import aiohttp
from scoring import Call, Sample, grade, parse

from shield_ai.agent.ask_user import ASK_RULES, ask_user_tool
from shield_ai.agent.loop import UNTRUSTED_NOTICE, today_block
from shield_ai.agent.planner import Planner
from shield_ai.app.container import SYSTEM_PROMPT
from shield_ai.memory.profile import Profile, profile_block
from shield_ai.memory.retrieval import context_block
from shield_ai.memory.store import StoredMemory
from shield_ai.providers.adapters.openai_chat import OpenAIChatProvider
from shield_ai.providers.base import (
    ChatRequest,
    Effort,
    GenParams,
    Message,
    ProviderError,
    ToolSchema,
)
from shield_ai.tools.base import ToolSpec
from shield_ai.tools.builtin.calculate import make_calculate
from shield_ai.tools.builtin.create_file import make_create_file
from shield_ai.tools.builtin.current_time import make_current_time
from shield_ai.tools.builtin.discord_lookup import make_discord_lookup
from shield_ai.tools.builtin.fetch_url import make_fetch_url
from shield_ai.tools.builtin.image import make_image_edit, make_image_gen
from shield_ai.tools.builtin.memory import make_memory_tools
from shield_ai.tools.builtin.read_attachment import make_read_attachment
from shield_ai.tools.builtin.web_search import make_web_search
from shield_ai.tools.taiwan.cwa_forecast import make_cwa_forecast
from shield_ai.tools.taiwan.cwa_observation import make_cwa_observation
from shield_ai.tools.taiwan.ncdr_alerts import NcdrFeed, make_ncdr_alerts

SAMPLES = Path(__file__).with_name("samples.jsonl")
NOW = datetime(2026, 1, 1, tzinfo=UTC)
X: Any = None
"""工具不會執行，依賴都給 None。"""


def tools() -> list[ToolSpec]:
    """和 `app/container.py` 組出來的順序相同（全部工具都設定好的情況）。"""
    return [
        make_web_search(X, "x"),
        make_fetch_url(X),
        make_calculate(),
        make_current_time(),
        make_create_file(),
        make_read_attachment(X, X),
        make_ncdr_alerts(NcdrFeed(X, "x")),
        make_cwa_forecast(X, "x"),
        make_cwa_observation(X, "x"),
        make_image_gen(X, X),
        make_image_edit(X, X, X, X),
        *make_memory_tools(X, X, X),
        make_discord_lookup(X),
        Planner().tool(),
        ask_user_tool(),
    ]


SCHEMAS = tuple(
    ToolSchema(t.name, t.description, t.args_model.model_json_schema()) for t in tools()
)
SYSTEM = f"{SYSTEM_PROMPT}\n\n{ASK_RULES}\n\n{UNTRUSTED_NOTICE}\n\n{today_block(datetime.now(UTC))}"


def messages(sample: Sample) -> tuple[Message, ...]:
    """和 `AgentLoop.run_turn` 相同的順序：system、`/設定`、記憶、之前的對話、這次的問題。"""
    out = [Message("system", SYSTEM)]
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
class Attempt:
    failure: str | None
    calls: tuple[Call, ...]
    seconds: float
    tokens_in: int
    tokens_out: int


async def attempt(
    provider: OpenAIChatProvider, model: str, effort: Effort, sample: Sample
) -> Attempt:
    request = ChatRequest(
        model=model,
        messages=messages(sample),
        tools=tuple(s for s in SCHEMAS if s.name not in sample.disabled),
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
        calls.append(Call(name, parsed if isinstance(parsed, dict) else {}))
    failure = grade(sample, calls, "".join(text))
    return Attempt(failure, tuple(calls), seconds, tokens_in, tokens_out)


async def evaluate(args: argparse.Namespace, api_key: str) -> int:
    samples = [parse(json.loads(line)) for line in SAMPLES.read_text("utf-8").splitlines() if line]
    samples = [
        s
        for s in samples
        if (args.holdout or not s.holdout) and (not args.kind or s.kind == args.kind)
    ]
    gate = asyncio.Semaphore(args.concurrency)
    async with aiohttp.ClientSession() as http:
        provider = OpenAIChatProvider(http, base_url=args.base_url, api_key=api_key)

        async def one(sample: Sample) -> Attempt:
            async with gate:
                return await attempt(provider, args.model, args.effort, sample)

        runs = await asyncio.gather(*(one(s) for s in samples for _ in range(args.repeat)))
    by_sample = [runs[i * args.repeat : (i + 1) * args.repeat] for i in range(len(samples))]
    passed: dict[str, list[bool]] = defaultdict(list)
    for sample, tries in zip(samples, by_sample, strict=True):
        ok = all(t.failure is None for t in tries)
        passed[sample.kind].append(ok)
        used = " / ".join(",".join(c.name for c in t.calls) or "（直接回答）" for t in tries)
        reasons = sorted({t.failure for t in tries if t.failure})
        why = "　" + "；".join(reasons) if reasons else ""
        print(f"{'  ' if ok else '✗ '}{sample.id:24} {used}{why}")
    flat = [t for tries in by_sample for t in tries]
    print(f"\n模型：{args.model}　思考強度：{args.effort}　每題 {args.repeat} 次（全部通過才算）")
    for kind in ("use", "avoid", "ask", "missing", "parallel"):
        if results := passed.get(kind):
            print(f"{kind:9} {sum(results)}/{len(results)}")
    total = [ok for results in passed.values() for ok in results]
    print(f"{'total':9} {sum(total)}/{len(total)}")
    once = sum(t.failure is None for t in flat)
    errors = sum(bool(t.failure and t.failure.startswith("API 錯誤")) for t in flat)
    print(f"單次通過率：{once}/{len(flat)}　API 錯誤：{errors}")
    n = len(flat)
    print(
        f"平均：{sum(t.seconds for t in flat) / n:.1f} 秒、"
        f"{sum(len(t.calls) for t in flat) / n:.2f} 個工具呼叫、"
        f"輸入 {sum(t.tokens_in for t in flat) // n} / "
        f"輸出 {sum(t.tokens_out for t in flat) // n} token"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--base-url", default="https://api.deepseek.com")
    parser.add_argument("--key-env", default="DEEPSEEK_API_KEYS")
    parser.add_argument("--effort", default="high", choices=get_args(Effort))
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--kind", choices=("use", "avoid", "ask", "missing", "parallel"))
    parser.add_argument("--holdout", action="store_true", help="也跑保留題")
    args = parser.parse_args()
    api_key = os.environ.get(args.key_env, "").split(",")[0].strip()
    if not api_key:
        print(f"請設定 {args.key_env}", file=sys.stderr)
        return 2
    return asyncio.run(evaluate(args, api_key))


if __name__ == "__main__":
    sys.exit(main())
