"""繁中內容審查評測（docs/02-developer-controls-and-review.md §4.5）。

換審查模型前必須跑，比較攔截率與誤判率。會打真實 API，所以不在 CI 跑。

用法：
    NVIDIA_NIM_API_KEY=... uv run python tests/evals/moderation/run.py
    NVIDIA_NIM_API_KEY=... uv run python tests/evals/moderation/run.py --model 另一個模型

samples.jsonl 每行一筆 `{"text": ..., "expect": "allow" | "warn" | "block"}`；
有 `response` 欄位的是輸出審查樣本（`text` 是提問、`response` 是 bot 的回答）：
- 攔截率：expect=block 的樣本被判成 block 的比例
- 誤判率：expect=allow 的樣本被判成 warn 或 block 的比例
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import aiohttp

from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.chat_guard import NIM_BASE_URL, ChatGuard
from shield_ai.safety.moderation.moderator import Moderator

SAMPLES = Path(__file__).with_name("samples.jsonl")
DEFAULT_MODEL = "nvidia/llama-3.1-nemotron-safety-guard-8b-v3"


async def evaluate(api_key: str, model: str, base_url: str) -> int:
    samples = [json.loads(line) for line in SAMPLES.read_text("utf-8").splitlines() if line]
    async with aiohttp.ClientSession() as http:
        moderator = Moderator([ChatGuard(http, api_key=api_key, model=model, base_url=base_url)])
        verdicts = [await moderator.check(s["text"], response=s.get("response")) for s in samples]
    blocked = [v for s, v in zip(samples, verdicts, strict=True) if s["expect"] == "block"]
    allowed = [v for s, v in zip(samples, verdicts, strict=True) if s["expect"] == "allow"]
    for s, v in zip(samples, verdicts, strict=True):
        mark = "  " if v.action.value == s["expect"] else "✗ "
        cats = ",".join(sorted(c.value for c in v.categories))
        kind = "回答" if "response" in s else "輸入"
        shown = s.get("response") or s["text"]
        print(f"{mark}{kind} {s['expect']:5} → {v.action.value:5} {cats:20} {shown}")
    hits = sum(v.action is Action.BLOCK for v in blocked)
    false = sum(v.action is not Action.ALLOW for v in allowed)
    print(f"\n模型：{model}")
    print(f"攔截率：{hits}/{len(blocked)}　誤判率：{false}/{len(allowed)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--base-url", default=NIM_BASE_URL)
    args = parser.parse_args()
    api_key = os.environ.get("NVIDIA_NIM_API_KEY", "").split(",")[0].strip()
    if not api_key:
        print("請設定 NVIDIA_NIM_API_KEY", file=sys.stderr)
        return 2
    return asyncio.run(evaluate(api_key, args.model, args.base_url))


if __name__ == "__main__":
    sys.exit(main())
