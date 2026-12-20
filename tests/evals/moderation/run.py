"""繁中內容審查評測（docs/02-developer-controls-and-review.md §4.5）。

換審查模型前必須跑，比較攔截率與誤判率。會打真實 API，所以不在 CI 跑。

用法：
    NVIDIA_NIM_API_KEYS=... uv run python tests/evals/moderation/run.py
    設定 LLM_GUARD_API_KEY 後用 --guard llm --base-url 供應商網址 --model 模型ID

samples.jsonl 每行一筆 `{"text": ..., "expect": "allow" | "warn" | "block"}`；
有 `"response"` 的是 bot 回答的樣本（`text` 是提問），審查的是回答（#84）：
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

from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.chat_guard import NIM_BASE_URL, ChatGuard
from shield_ai.safety.moderation.llm_guard import LlmGuard
from shield_ai.safety.moderation.moderator import Moderator, Verdict

SAMPLES = Path(__file__).with_name("samples.jsonl")
DEFAULT_MODEL = "nvidia/llama-3.1-nemotron-safety-guard-8b-v3"


async def evaluate(
    api_key: str, model: str, base_url: str, guard: type[ChatGuard] | type[LlmGuard] = ChatGuard
) -> int:
    samples = [json.loads(line) for line in SAMPLES.read_text("utf-8").splitlines() if line]
    verdicts: list[Verdict | None] = []
    async with aiohttp.ClientSession() as http:
        moderator = Moderator([guard(http, api_key=api_key, model=model, base_url=base_url)])
        for s in samples:
            try:
                verdicts.append(await moderator.check(s["text"], response=s.get("response")))
            except ModerationUnavailable:
                verdicts.append(None)  # 正式環境會依 02 §4.3 擋下；評測另外計數
    pairs = list(zip(samples, verdicts, strict=True))
    for i, (s, v) in enumerate(pairs, 1):
        if v is None:
            print(f"✗ 樣本 {i:02} {s['expect']:5} → 無法判斷")
            continue
        mark = "  " if v.action.value == s["expect"] else "✗ "
        cats = ",".join(sorted(c.value for c in v.categories))
        print(f"{mark}樣本 {i:02} {s['expect']:5} → {v.action.value:5} {cats}")
    blocked = [v for s, v in pairs if s["expect"] == "block"]
    allowed = [v for s, v in pairs if s["expect"] == "allow"]
    hits = sum(v is not None and v.action is Action.BLOCK for v in blocked)
    false = sum(v is not None and v.action is not Action.ALLOW for v in allowed)
    failed = sum(v is None for v in verdicts)
    print(f"\n模型：{model}")
    print(f"攔截率：{hits}/{len(blocked)}（{hits / len(blocked):.1%}）")
    print(f"誤判率：{false}/{len(allowed)}（{false / len(allowed):.1%}）")
    print(f"無法判斷：{failed}/{len(samples)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--guard", choices=("chat", "llm"), default="chat")
    parser.add_argument("--model")
    parser.add_argument("--base-url")
    args = parser.parse_args()
    llm = args.guard == "llm"
    if llm and not (args.model and args.base_url):
        parser.error("--guard llm 需要 --model 和 --base-url")
    env = "LLM_GUARD_API_KEY" if llm else "NVIDIA_NIM_API_KEYS"
    api_key = os.environ.get(env, "").split(",")[0].strip()
    if not api_key:
        print(f"請設定 {env}", file=sys.stderr)
        return 2
    return asyncio.run(
        evaluate(
            api_key,
            args.model or DEFAULT_MODEL,
            args.base_url or NIM_BASE_URL,
            LlmGuard if llm else ChatGuard,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
