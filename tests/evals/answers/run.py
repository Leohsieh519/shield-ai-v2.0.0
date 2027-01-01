"""回答品質評測（#597）：用正式環境的 Agent 迴圈真的回答一次，再評分。

和 `tools/` 不同，這裡工具會執行：真的搜尋（Exa，扣額度）、讀網頁、派子 Agent、產生檔案。
沒有接 Discord、資料庫、審查與記憶；天氣、記憶這類工具仍在清單上，但呼叫會失敗。

- 程式檢查：該查的有沒有查、讀了幾頁幾個網站、不該查的有沒有查、詳細研究有沒有附上有來源的
  Markdown 檔。
- 評審模型（`--judge`，用和回答不同的模型）：`answer_scoring.CRITERIA` 逐項判斷。

每題的完整回答存在 `data/evals/`（不進版控）：`.md` 給人看，`.json` 給之後的版本比較用。

用法（沒設定環境變數時會用隱藏輸入問金鑰）：
    uv run python tests/evals/answers/run.py
    uv run python tests/evals/answers/run.py --tier direct --model deepseek:deepseek-flash
    uv run python tests/evals/answers/run.py --tier assistant
    uv run python tests/evals/answers/run.py --only look-links look-long-page
"""

import argparse
import asyncio
import importlib.util
import json
import logging
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import aiohttp
import structlog
from answer_scoring import (
    CRITERIA,
    JUDGE_SYSTEM,
    TIERS,
    Answer,
    Sample,
    check,
    judge_prompt,
    list_share,
    totals,
    verdict,
)

from shield_ai.agent.delegate import load_agents
from shield_ai.agent.events import (
    FileProduced,
    QuestionAsked,
    ToolCallFinished,
    TurnCompleted,
    TurnFailed,
)
from shield_ai.agent.inbound import InboundMessage, Persona, Scope, UserRef
from shield_ai.agent.loop import AgentLoop
from shield_ai.agent.planner import Planner
from shield_ai.app.container import SYSTEM_PROMPT
from shield_ai.app.settings import CONFIG_DIR
from shield_ai.assistants.builtin import BUILTIN
from shield_ai.providers.base import (
    ChatProvider,
    ChatRequest,
    Message,
    ProviderError,
)
from shield_ai.providers.router import Choice, Router
from shield_ai.safety import netguard
from shield_ai.tools.base import ToolContext, ToolResult, ToolSpec
from shield_ai.tools.builtin.web_search import PARTIAL, UNOPENED
from shield_ai.tools.registry import ToolDeps, build_tools

SAMPLES = Path(__file__).with_name("samples.jsonl")
OUT = Path("data/evals")


def _load_tool_eval() -> ModuleType:
    # 共用工具評測的工具清單、Skill 與模型設定；都叫 run.py，用路徑載入、換個名字
    path = Path(__file__).parents[1] / "tools" / "run.py"
    sys.path.insert(0, str(path.parent))  # 它自己 import 同一個資料夾的 scoring
    spec = importlib.util.spec_from_file_location("tool_eval_run", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool_eval = _load_tool_eval()


class NoSessions:
    """有 `sessions` 才會提供 `ask_user`；評測不用真的存。"""

    async def save(self, *args: Any, **kwargs: Any) -> None: ...

    async def delete_running(self, session_id: str) -> None: ...


def counted(tool: ToolSpec, answer: Answer) -> ToolSpec:
    """執行成功就記下名稱與讀到的網頁；子 Agent 用的也會記到（同一份 `ToolSpec`）。"""

    async def run(args: Any, ctx: ToolContext) -> ToolResult:
        result = await tool.func(args, ctx)
        if not result.is_error:
            answer.calls.append(tool.name)
            answer.pages.extend(u for u in result.sources if u not in answer.pages)
            if tool.name == "web_search":
                answer.unopened += result.content.count(UNOPENED)
                answer.partial += result.content.count(PARTIAL)
        return result

    return replace(tool, func=run)


def router(chat: ChatProvider, model: str) -> Router:
    """固定用這個模型；標成能調思考強度，才會送出 `/設定` 的預設值「高」。"""
    choice = Choice(model, model, model, chat, reasoning="toggle")

    async def source(user_id: int) -> Sequence[Choice]:
        return (choice,)

    return Router(source)


def persona_of(sample: Sample) -> Persona | None:
    if sample.persona is not None:
        return Persona("小助手", "🤖", sample.persona)
    if sample.assistant is None:
        return None
    found = next(b for b in BUILTIN if b.name == sample.assistant)
    return Persona(found.name, found.icon, found.persona)


async def respond(chat: ChatProvider, model: str, deps: ToolDeps, sample: Sample) -> Answer:
    """和正式環境相同的系統提示、工具、Skill 與子 Agent，跑完一個回合。"""
    answer = Answer()
    built = build_tools(deps)
    loop = AgentLoop(
        router(chat, model),
        tools=[counted(t, answer) for t in built],
        agents=list(load_agents(CONFIG_DIR / "agents", {t.name for t in built}).values()),
        agent_router=lambda role: router(chat, model),
        system_prompt=SYSTEM_PROMPT,
        planner=Planner(),
        sessions=NoSessions(),  # type: ignore[arg-type]
        skills=tool_eval.SKILLS,
    )
    inbound = InboundMessage(
        "discord",
        UserRef(1, "u"),
        Scope(channel_id=1),
        sample.text,
        persona=persona_of(sample),
    )
    start = time.monotonic()
    async for event in loop.run_turn(inbound, session_id=sample.id):
        match event:
            case TurnCompleted():
                answer.text = event.text
            case ToolCallFinished(name=name, ok=ok, error=error) if "›" not in name:
                answer.steps.append(name if ok else f"{name}（失敗：{error}）")
            case TurnFailed():
                answer.error = f"回答失敗：{event.message}"
            case QuestionAsked():
                answer.error = "反問使用者，沒有直接做"
            case FileProduced(name=name, data=data, source=source) if data is not None:
                answer.files[name] = data.decode() if source is None else source
    answer.seconds = time.monotonic() - start
    return answer


async def judge(
    chat: ChatProvider, model: str, sample: Sample, answer: Answer
) -> tuple[dict[str, bool] | None, str]:
    """評審的（各項結果, 缺點）；問三次都沒有合格的結果就是 (None, 最後一次的原因)。"""
    messages = (Message("system", JUDGE_SYSTEM), Message("user", judge_prompt(sample, answer)))
    failed = ""
    for _ in range(3):
        reply = ""
        try:
            async for chunk in chat.stream(ChatRequest(model=model, messages=messages)):
                reply += chunk.text_delta or ""
        except ProviderError as exc:
            failed = str(exc)
            continue
        if (found := verdict(reply)) is not None:
            return found
        failed = f"格式不對：{reply[:200]!r}"
    return None, failed


def markdown(rows: Sequence[dict[str, Any]]) -> str:
    parts = []
    for row in rows:
        answer = row["answer"]
        parts.append(f"# {row['text']}\n\n{answer['text'] or '（沒有回答）'}")
        parts += [f"## 附檔 {name}\n\n{body}" for name, body in answer["files"].items()]
    return "\n\n---\n\n".join(parts) + "\n"


def save(result: dict[str, Any]) -> Path:
    """存下完整回答，回傳給人看的那一份。"""
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"answers-{datetime.now():%m%d-%H%M%S}.md"
    path.write_text(markdown(result["rows"]), "utf-8")
    path.with_suffix(".json").write_text(json.dumps(result, ensure_ascii=False, indent=1), "utf-8")
    return path


async def evaluate(args: argparse.Namespace, targets: Sequence[Any], keys: dict[str, str]) -> int:
    samples = [Sample(**json.loads(x)) for x in SAMPLES.read_text("utf-8").splitlines() if x]
    samples = [s for s in samples if not args.tier or s.tier in args.tier]
    samples = [s for s in samples if not args.only or s.id in args.only]
    gate = asyncio.Semaphore(args.concurrency)
    writer, judge_target = targets
    async with aiohttp.ClientSession() as http, netguard.create_session() as web:
        chat = tool_eval.provider(http, writer, keys[writer.key_env])
        critic = tool_eval.provider(http, judge_target, keys[judge_target.key_env])
        deps = replace(tool_eval.tool_deps(), http=http, web=web, exa_key=keys["EXA_API_KEY"])

        async def one(sample: Sample) -> dict[str, Any]:
            async with gate:
                answer = await respond(chat, writer.model, deps, sample)
                scores, reason = None, ""
                if answer.text:
                    scores, reason = await judge(critic, judge_target.model, sample, answer)
            print(f"完成 {sample.id}（{answer.seconds:.0f} 秒）", file=sys.stderr)
            return {
                **asdict(sample),
                "answer": {**asdict(answer), "sites": sorted(answer.sites)},
                "problems": check(sample, answer),
                "scores": scores,
                "reason": reason,
            }

        rows = await asyncio.gather(*(one(s) for s in samples))
    path = save({"model": writer.label, "judge": judge_target.label, "rows": rows})
    print(summary(rows))
    print(f"\n回答：{writer.label}　評審：{judge_target.label}")
    print(f"完整回答：{path}")
    return 0


def summary(rows: Sequence[dict[str, Any]]) -> str:
    lines = []
    for row in rows:
        answer, scores = row["answer"], row["scores"]
        missed = [k for k, ok in (scores or {}).items() if not ok]
        notes = [*row["problems"], *(["評審沒有給分"] if scores is None else missed)]
        used = (
            f"搜尋 {answer['calls'].count('web_search')}、讀 {len(answer['pages'])} 頁／"
            f"{len(answer['sites'])} 站（打不開 {answer['unopened']}、"
            f"用搜尋服務的內文 {answer['partial']}）"
        )
        share = f"清單 {list_share(answer['text']):.0%}"
        lines.append(
            f"{'✗' if notes else ' '} {row['id']:22} {answer['seconds']:4.0f} 秒　{used}　{share}　"
            + "；".join(notes)
        )
        if row["tier"] == "deep":
            lines.append(f"      過程：{' → '.join(answer['steps'])}")
        if row["reason"]:
            lines.append(f"      評審：{row['reason']}")
    judged = [r["scores"] for r in rows if r["scores"] is not None]
    clean = sum(not r["problems"] for r in rows)
    table = tool_eval.table(["程式檢查", *CRITERIA], [[f"{clean}/{len(rows)}", *totals(judged)]])
    return "\n".join([*lines, "", table])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="aither:aither-nova", help="回答的模型，`廠商:模型`")
    parser.add_argument("--judge", default="aither:aither-titan", help="評審模型，`廠商:模型`")
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--tier", nargs="+", choices=TIERS, help="只跑這幾級（空格分隔）")
    parser.add_argument("--only", nargs="+", metavar="ID", help="只跑這幾題（空格分隔）")
    args = parser.parse_args()
    # Agent 迴圈每一步都會印日誌；評測只看警告
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    targets = [tool_eval.targets(m, "", "")[0] for m in (args.model, args.judge)]
    if (keys := tool_eval.api_keys(targets)) is None:
        return 2
    if not (exa := tool_eval.secret("EXA_API_KEY")):
        print("請設定 EXA_API_KEY", file=sys.stderr)
        return 2
    return asyncio.run(evaluate(args, targets, {**keys, "EXA_API_KEY": exa}))


if __name__ == "__main__":
    sys.exit(main())
