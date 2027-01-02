"""回答前挑記憶的評測（#734、10 §5.2）：用真的模型從 30 條記憶裡挑，和關鍵字檢索比較。

會打真實 API，所以不在 CI 跑。改 `memory/selection.py` 的 prompt 或換 `fast` 模型時跑一次。

用法（沒設定環境變數時會用隱藏輸入問金鑰）：
    uv run python tests/evals/memory/run_select.py --model aither:aither-nova

select.jsonl 每行一題：`want` 是一定要帶到的記憶的關鍵字（空的 = 一條都不該帶），
`allow` 是帶了也合理的，其他都算多帶；`earlier` 是上一輪問答（選填）。
"""

import argparse
import asyncio
import importlib.util
import json
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import aiohttp

from shield_ai.memory.retrieval import BASIC_ITEMS, MAX_ITEMS, score, terms
from shield_ai.memory.selection import TIMEOUT_S, MemorySelector
from shield_ai.memory.store import ANYWHERE, StoredMemory
from shield_ai.providers.base import ChatRequest, GenParams, Message

HERE = Path(__file__).parent
NOW = datetime(2027, 1, 2, tzinfo=UTC)
MEMORIES = [
    "不吃辣",
    "養了一隻柴犬叫麻糬",
    "在學 Rust",
    "送禮預算通常在一千元以內",
    "對花生過敏",
    "正在準備多益考試，目標 800 分",
    "喜歡爬山，週末常去郊山",
    "電腦是 MacBook Air",
    "騎機車通勤",
    "不喝咖啡，喝茶",
    "在做一個 Discord 機器人",
    "喜歡科幻小說",
    "有一個國小三年級的女兒",
    "租屋，和兩個室友同住",
    "寫程式偏好 TypeScript",
    "在練吉他，剛學會封閉和弦",
    "早睡，晚上十一點前睡覺",
    "在存錢買房",
    "喜歡日式料理",
    "每週二晚上有日文課",
    "是素描社的社長",
    "看影集喜歡懸疑類",
    "用 Notion 做筆記",
    "不喜歡太長的電影",
    "膝蓋受過傷，不能跑步",
    "家裡有一台 3D 列印機",
    "旅行喜歡自由行",
    "手機是 Pixel",
    "在經營一個烘焙粉專",
    "喜歡看棒球",
]
"""基本資料（稱呼、所在地、職業）一律帶入，不用挑，所以不在這裡。"""


def load_tool_eval() -> ModuleType:
    """`tests/evals/tools/run.py`：模型、金鑰與連線方式共用同一套。"""
    path = HERE.parent / "tools" / "run.py"
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location("tool_eval", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["tool_eval"] = module
    spec.loader.exec_module(module)
    return module


def stored() -> list[StoredMemory]:
    return [
        StoredMemory(i, f"使用者{c}", "fact", ANYWHERE, 0.5, 0, None, NOW - timedelta(days=90 - i))
        for i, c in enumerate(MEMORIES, 1)
    ]


def by_keyword(memories: Sequence[StoredMemory], text: str) -> list[StoredMemory]:
    """現在的做法：照分數取前幾條。有 3 條基本資料的人（稱呼、所在地、職業），只剩這些名額。"""
    words = terms(text)
    ranked = sorted(memories, key=lambda m: score(m, words, NOW), reverse=True)
    return ranked[: MAX_ITEMS - BASIC_ITEMS]


def grade(sample: dict[str, Any], picked: Sequence[StoredMemory]) -> tuple[int, list[str]]:
    """（帶到幾條該用的, 多帶的）。"""
    hits = sum(any(w in m.content for m in picked) for w in sample["want"])
    fine = [*sample["want"], *sample.get("allow", [])]
    return hits, [m.content for m in picked if not any(w in m.content for w in fine)]


async def evaluate(tool_eval: ModuleType, target: Any, key: str, concurrency: int) -> int:
    lines = (HERE / "select.jsonl").read_text("utf-8").splitlines()
    samples = [json.loads(line) for line in lines if line]
    memories = stored()
    gate = asyncio.Semaphore(concurrency)
    async with aiohttp.ClientSession() as http:
        chat = tool_eval.provider(http, target, key)

        async def complete(user_id: int, session_id: str, messages: Sequence[Message]) -> str:
            request = ChatRequest(
                model=target.model, messages=tuple(messages), params=GenParams(temperature=0)
            )
            return "".join([c.text_delta or "" async for c in chat.stream(request)])

        selector = MemorySelector(complete, timeout_s=60)

        async def one(sample: dict[str, Any]) -> tuple[list[StoredMemory] | None, float]:
            earlier = [
                m
                for q, a in sample.get("earlier", [])
                for m in (Message("user", q), Message("assistant", a))
            ]
            async with gate:
                start = time.monotonic()
                try:
                    picked = await selector.pick(1, "eval", memories, sample["text"], earlier)
                except Exception as exc:
                    print(f"失敗：{sample['text'][:20]}：{type(exc).__name__}", file=sys.stderr)
                    return None, time.monotonic() - start
                return picked, time.monotonic() - start

        results = await asyncio.gather(*(one(s) for s in samples))

    total = sum(len(s["want"]) for s in samples)
    quiet_total = sum(not s["want"] for s in samples)
    rows = []
    for label in ("關鍵字（現在）", f"小模型挑（{target.label}）"):
        hits = extra = quiet = 0
        for sample, (chosen, seconds) in zip(samples, results, strict=True):
            keyword = label.startswith("關鍵字")
            # 太慢或失敗時，正式環境會改用關鍵字，照樣這樣計分
            fallback = chosen is None or seconds > TIMEOUT_S
            by_words = keyword or fallback
            picked = by_keyword(memories, sample["text"]) if by_words else chosen or []
            found, more = grade(sample, picked)
            hits, extra = hits + found, extra + len(more)
            quiet += not sample["want"] and not picked
            if not keyword:
                mark = "  " if found == len(sample["want"]) and not more else "✗ "
                names = [m.content.removeprefix("使用者") for m in picked]
                note = "（改用關鍵字）" if fallback else ""
                print(f"{mark}{sample['text'][-24:]!r} → {names}{note}")
        rows.append([label, f"{hits}/{total}", extra, f"{quiet}/{quiet_total}"])
    print("\n" + tool_eval.table(["做法", "該用的有帶", "多帶的", "不該帶的題目沒帶"], rows))
    took = sorted(s for _, s in results)
    late = sum(s > TIMEOUT_S for s in took)
    failed = sum(p is None for p, _ in results)
    print(
        f"\n時間：中位數 {took[len(took) // 2]:.1f} 秒、最久 {took[-1]:.1f} 秒；"
        f"超過 {TIMEOUT_S} 秒（正式環境會改用關鍵字）{late} 題；失敗 {failed} 題"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--model", default="aither:aither-nova", help="`廠商:模型`")
    parser.add_argument("--concurrency", type=int, default=2)
    args = parser.parse_args()
    tool_eval = load_tool_eval()
    target = tool_eval.targets(args.model, "", "")[0]
    if (keys := tool_eval.api_keys([target])) is None:
        return 2
    return asyncio.run(evaluate(tool_eval, target, keys[target.key_env], args.concurrency))


if __name__ == "__main__":
    sys.exit(main())
