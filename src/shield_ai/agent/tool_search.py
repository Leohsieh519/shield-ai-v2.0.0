"""`tool_search`：找出延遲載入的工具（#233 提案第 4 節）。

- 只有在有 `loading="deferred"` 的工具時才提供；說明列出這些工具的名稱與一句話。
- 比對名稱、`keywords`、`group`、說明與使用時機；中文用 `memory.retrieval.terms` 切詞。
- 找到的工具由 Agent 迴圈在**下一步**送出完整定義，接在工具清單最後面，整段對話保留：
  清單變動會讓 prompt 快取失效，保留下來只失效一次（05 §7）。
"""

from collections.abc import Iterable, Sequence

from pydantic import BaseModel, Field

from shield_ai.memory.retrieval import terms
from shield_ai.tools.base import Risk, ToolFunc, ToolSpec

TOOL_SEARCH = "tool_search"
MAX_RESULTS = 5


class ToolSearchArgs(BaseModel):
    query: str = Field(
        min_length=1,
        max_length=200,
        description="What you want to do, e.g. 查台中明天的空氣品質",
    )


def search(specs: Iterable[ToolSpec], query: str, limit: int = MAX_RESULTS) -> list[ToolSpec]:
    """依符合的詞計分：名稱與關鍵字 3 分、分組 2 分、說明與使用時機 1 分；同分照原本的順序。"""
    words = set(terms(query))
    scored: list[tuple[int, ToolSpec]] = []
    for spec in specs:
        fields = (
            (3, f"{spec.name} {' '.join(spec.keywords)}".casefold()),
            (2, spec.group.casefold()),
            (1, f"{spec.description} {spec.when_to_use}".casefold()),
        )
        score = sum(weight for word in words for weight, text in fields if word in text)
        if score:
            scored.append((score, spec))
    scored.sort(key=lambda item: -item[0])
    return [spec for _, spec in scored[:limit]]


def tool_search_tool(deferred: Sequence[ToolSpec], run: ToolFunc) -> ToolSpec:
    """`run` 由 Agent 迴圈提供：它知道這回合看得到、已經載入哪些工具。"""
    listed = "\n".join(f"- {t.name}（{t.group}）: {t.description}" for t in deferred)
    return ToolSpec(
        name=TOOL_SEARCH,
        description="Find more tools by describing what you want to do.",
        when_to_use=(
            "none of the tools you have fits the task. The tools found can be called from the "
            f"next step. Not loaded yet:\n{listed}"
        ),
        args_model=ToolSearchArgs,
        func=run,
        risk=Risk.NONE,
        cost_weight=0,  # 找工具不算工具使用次數
        timeout_s=5,
    )
