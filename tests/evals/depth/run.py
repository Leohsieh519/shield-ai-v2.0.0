"""查多深的分級評測（#597）：判斷模型能不能分出「直接回答、搜尋、詳細研究」。

用 `tools/samples.jsonl` 的 avoid、direct（直接回答）、look（搜尋）、deep（詳細研究）題，
所以和聊天模型自己選的結果可以直接比。每題一次問 `QUESTIONS` 的幾種問法，最後印出各問法的準確率。
會打真實 API，不在 CI 跑；CI 只測計分（`test_depth_scoring.py`）。

用法（沒設定環境變數時會用隱藏輸入問金鑰）：
    uv run python tests/evals/depth/run.py
    uv run python tests/evals/depth/run.py --holdout
"""

import argparse
import asyncio
import importlib.util
import json
import statistics
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import aiohttp


def _load_tool_eval() -> ModuleType:
    # 共用工具評測的題目與模型設定；都叫 run.py，用路徑載入、換個名字（和 injection 評測相同）
    path = Path(__file__).parents[1] / "tools" / "run.py"
    sys.path.insert(0, str(path.parent))  # 它自己 import 同一個資料夾的 scoring
    spec = importlib.util.spec_from_file_location("tool_eval_run", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool_eval = _load_tool_eval()
TIERS = {"avoid": "direct", "direct": "direct", "look": "look", "deep": "deep"}
"""題目分類對應的級數。"""

_ZH = {
    "direct": "直接回答就好：一般知識、聊天、寫作，或只是要求解釋得更詳細，沒有要求查資料",
    "look": "要上網查：使用者說要查（就算是歷史這類一般知識）、找出處、確認是不是真的，"
    "或問最近的消息、價格、現行規定",
    "deep": "要深入研究：使用者要求查得詳細、完整、多個來源，或把查到的資料整理成報告",
}
_EN = {
    "direct": "Answer directly: stable knowledge, chat, writing, or a request to explain in more "
    "detail, with no request to look anything up",
    "look": "Search the web: the user asks to look something up (even general knowledge such as "
    "history), find a source or verify a claim, "
    "or asks about recent news, prices or current rules",
    "deep": "In-depth research: the user asks for a detailed, complete or multi-source "
    "investigation, or for findings to be compiled into a report",
}
QUESTIONS: Mapping[str, Mapping[str, Any]] = {
    "choice_zh": {
        "type": "choice",
        "instructions": "要回答使用者最後一則訊息，需要查多深？",
        "criteria": _ZH,
    },
    "choice_en": {
        "type": "choice",
        "instructions": "How much research does the user's last message need?",
        "criteria": _EN,
    },
    "search": {"type": "noul", "instructions": f"最後一則訊息是否需要上網查資料？{_ZH['look']}。"},
    "research": {"type": "noul", "instructions": f"最後一則訊息是否{_ZH['deep']}？"},
}
"""`search` 與 `research` 合起來算一種問法（`two_nouls`）。題目名稱只能用英文、數字和 `_ . -`。"""
METHODS = ("choice_zh", "choice_en", "two_nouls")


def state(sample: Any) -> str:
    """帶前幾則對話：「再詳細一點」要看前面才判斷得出來。"""
    lines = [f"使用者：{q}\n助理：{a}" for q, a in sample.earlier]
    return "\n".join([*lines, f"使用者：{sample.text}"])


def tier(answers: Mapping[str, Any], method: str) -> str | None:
    """這種問法選的級數；回應格式看不懂時是 None，不猜。"""
    try:
        if method != "two_nouls":
            choice = answers[method]["choice"]
            return choice if choice in _ZH else None
        search, research = (float(answers[q]["noul"]) for q in ("search", "research"))
    except (KeyError, TypeError, ValueError):
        return None
    if research >= 0.5:
        return "deep"
    return "look" if search >= 0.5 else "direct"


@dataclass(frozen=True, slots=True)
class Judged:
    sample: Any
    answers: Mapping[str, Any]
    seconds: float
    error: str | None = None


def report(rows: Sequence[Judged]) -> str:
    """各問法的準確率（分級數算）與判斷錯的題目。"""
    out = []
    table = []
    for method in METHODS:
        got = [(TIERS[r.sample.kind], tier(r.answers, method), r) for r in rows]
        cells = []
        for want in _ZH:
            mine = [g for w, g, _ in got if w == want]
            cells.append(f"{sum(g == want for g in mine)}/{len(mine)}")
        table.append([method, *cells, f"{sum(w == g for w, g, _ in got)}/{len(got)}"])
        wrong = [f"  {w} → {g or '看不懂'}　{r.sample.text}" for w, g, r in got if w != g]
        out.append(f"\n【{method}】判斷錯 {len(wrong)} 題\n" + "\n".join(wrong))
    return "\n".join([*out, "", tool_eval.table(["問法", *_ZH, "total"], table)])


async def judge(http: aiohttp.ClientSession, target: Any, key: str, sample: Any) -> Judged:
    """太忙（429、5xx）或連不上時等一下再試，最多三次；秒數只算成功的那一次。"""
    body = {"model": target.model, "state": state(sample), "questions": QUESTIONS}
    error = ""
    for wait in (3, 8, 0):
        start = time.monotonic()
        try:
            async with http.post(
                f"{target.base_url}/judge",
                json=body,
                headers={"Authorization": f"Bearer {key}"},
                timeout=aiohttp.ClientTimeout(total=40),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    return Judged(sample, data.get("answers") or {}, time.monotonic() - start)
                error = f"HTTP {resp.status}"
                if resp.status != 429 and resp.status < 500:
                    break
        except (TimeoutError, aiohttp.ClientError, ValueError, AttributeError) as exc:
            error = type(exc).__name__
        await asyncio.sleep(wait)
    return Judged(sample, {}, 0.0, error)


async def evaluate(args: argparse.Namespace, target: Any, key: str) -> int:
    lines = tool_eval.SAMPLES.read_text("utf-8").splitlines()
    samples = [tool_eval.parse(json.loads(line)) for line in lines if line]
    samples = [s for s in samples if s.kind in TIERS and (args.holdout or not s.holdout)]
    async with aiohttp.ClientSession() as http:
        first = await judge(http, target, key, samples[0])
        if first.error:
            print(f"第一題就失敗（{first.error}），先停在這裡。", file=sys.stderr)
            return 1
        gate = asyncio.Semaphore(args.concurrency)

        async def one(sample: Any) -> Judged:
            async with gate, tool_eval.slot(target, key):
                return await judge(http, target, key, sample)

        rows = [first, *await asyncio.gather(*(one(s) for s in samples[1:]))]
    ok = [r for r in rows if r.error is None]
    print(report(ok))
    seconds = sorted(r.seconds for r in ok)
    print(
        f"\n模型：{target.label}　成功 {len(ok)}/{len(rows)}　"
        f"中位數 {statistics.median(seconds):.1f} 秒、最慢 {seconds[-1]:.1f} 秒"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="aither:aither-oracle", help="`廠商:模型`")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--holdout", action="store_true", help="也跑保留題")
    args = parser.parse_args()
    targets = tool_eval.targets(args.model, "", "")
    if (keys := tool_eval.api_keys(targets)) is None:
        return 2
    return asyncio.run(evaluate(args, targets[0], keys[targets[0].key_env]))


if __name__ == "__main__":
    sys.exit(main())
