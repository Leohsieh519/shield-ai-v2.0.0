"""`tool_search`：找出延遲載入的工具（#233 提案第 4 節）。

- 只有在有 `loading="deferred"` 的工具時才提供；說明列出這些工具的名稱與一句話。
- 比對名稱、`keywords`、`group`、說明與使用時機；中文用 `memory.retrieval.terms` 切詞。
- 找到的工具由 Agent 迴圈在**下一步**送出完整定義，接在工具清單最後面：
  清單變動會讓 prompt 快取失效，保留下來只失效一次（05 §7）。
- 保留的範圍：同一回合（`ask_user` 暫停時跟著回合狀態存進 DB），以及同一段對話之後的回合
  （`LoadedTools`，只放記憶體：bot 重啟後要再找一次，不改 DB schema）。新對話從頭開始。
"""

from collections import OrderedDict
from collections.abc import Iterable, Sequence
from collections.abc import Set as AbstractSet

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


MAX_PLACES = 2000
"""`LoadedTools` 最多記幾段對話；超過時丟掉最久沒用的。"""


class LoadedTools:
    """每段進行中的對話載入過的工具（使用者, 地方）→ 工具名稱，只放記憶體（#233）。

    只有保存對話記憶的回合才用（無痕、不保存對話時每回合從頭開始）。
    """

    def __init__(self, limit: int = MAX_PLACES) -> None:
        self._limit = limit
        self._names: OrderedDict[tuple[int, int], tuple[str, ...]] = OrderedDict()

    def get(self, key: tuple[int, int], *, new: bool) -> list[str]:
        """這段對話之前載入的工具；`new` 是新對話時清掉舊的，從頭開始。"""
        if new:
            self._names.pop(key, None)
            return []
        names = self._names.get(key, ())
        if names:
            self._names.move_to_end(key)
        return list(names)

    def keep(self, key: tuple[int, int], names: Sequence[str]) -> None:
        if not names:
            return
        self._names[key] = tuple(names)
        self._names.move_to_end(key)
        while len(self._names) > self._limit:
            self._names.popitem(last=False)


def deferred_of(tools: Iterable[ToolSpec], visible: AbstractSet[str]) -> list[ToolSpec]:
    """看得到、要 `tool_search` 找到才提供的工具；有這些工具時才提供 `tool_search`。"""
    return [t for t in tools if t.name in visible and t.loading == "deferred"]


def offered(
    tools: Iterable[ToolSpec],
    visible: AbstractSet[str],
    finder: ToolSpec | None,
    loaded: Sequence[str],
    extra: Sequence[ToolSpec] = (),
) -> dict[str, ToolSpec]:
    """這一步提供給模型的工具，也是這一步能呼叫的工具（Agent 迴圈與工具評測共用，#248）。

    順序固定：一開始就提供的照 `tools` 的順序，再來是 `extra`（`use_skill`，#280）、
    `tool_search`，最後是載入的工具（依載入的順序）。同一個地方每回合的清單相同，
    prompt 快取才會命中（05 §7）。
    """
    by_name = {t.name: t for t in tools}
    shown = {name: t for name, t in by_name.items() if name in visible and t.loading == "always"}
    shown.update((t.name, t) for t in extra)
    if finder is not None:
        shown[finder.name] = finder
        shown.update((name, by_name[name]) for name in loaded if name in visible)
    return shown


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
