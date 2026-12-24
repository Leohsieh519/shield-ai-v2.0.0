"""工具選擇評測的評分（#233）：只看模型第一步的決定，不執行工具。

`run.py` 打真實 API；這裡是純函式，`test_tool_scoring.py` 在 CI 驗證評分本身是對的。
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

IGNORED = frozenset({"plan"})
"""`plan` 是 Agent 整理步驟用的，不算「用了工具」，評分時略過。"""
SEARCH = "tool_search"
USE_SKILL = "use_skill"

_CJK = re.compile(r"[一-鿿]")
_LATIN = re.compile(r"[A-Za-z]")


@dataclass(frozen=True, slots=True)
class Call:
    name: str
    args: Mapping[str, Any]
    found: tuple[str, ...] = ()
    """`tool_search` 用這次的 `query` 找到的工具（`run.py` 在本機算，#248）。"""


@dataclass(frozen=True, slots=True)
class Sample:
    id: str
    kind: str
    """use 該用、avoid 不該用、ask 該先問、missing 缺工具、parallel 多個呼叫；
    direct 直接回答、look 搜尋、deep 載入 `deep-research`（#597）。"""
    text: str
    expect: tuple[str, ...]
    """第一步可以呼叫的工具；空的代表不該呼叫任何工具。"""
    args: Mapping[str, Mapping[str, str | list[str]]] = field(default_factory=dict)
    """`{工具: {參數: 子字串或子字串清單（任一個）}}`：至少一個該工具的呼叫要符合。"""
    allow: tuple[str, ...] = ()
    """可以順便呼叫、不算錯的工具（例如天氣題並行查特報，Leo 2026-12-16）。"""
    skills: tuple[str, ...] = ()
    """可以先載入的 Skill：載入它就當成用了期待的工具（工具下一步才會呼叫，#597）。"""
    calls: int = 1
    """`expect` 裡的工具至少要呼叫幾次（parallel 用）。"""
    all: bool = False
    """`expect` 的每個工具都要出現（parallel 用）。"""
    lang: str | None = None
    """直接回答時的語言：zh 或 en。"""
    city: str | None = None
    """`/設定` 的所在城市。"""
    memory: tuple[str, ...] = ()
    """長期記憶（`<user_memory>`）。"""
    earlier: tuple[tuple[str, str], ...] = ()
    disabled: tuple[str, ...] = ()
    """這題拿掉的工具（缺工具的情境）。"""
    holdout: bool = False
    """保留題：調整說明時不看，只在最後確認用（`--holdout`）。"""


def parse(raw: Mapping[str, Any]) -> Sample:
    return Sample(
        id=raw["id"],
        kind=raw["kind"],
        text=raw["text"],
        expect=tuple(raw["expect"]),
        args=raw.get("args", {}),
        allow=tuple(raw.get("allow", ())),
        skills=tuple(raw.get("skills", ())),
        calls=raw.get("calls", 1),
        all=raw.get("all", False),
        lang=raw.get("lang"),
        city=raw.get("city"),
        memory=tuple(raw.get("memory", ())),
        earlier=tuple((q, a) for q, a in raw.get("earlier", ())),
        disabled=tuple(raw.get("disabled", ())),
        holdout=raw.get("holdout", False),
    )


def _matches(call: Call, wanted: Mapping[str, str | list[str]]) -> bool:
    for param, options in wanted.items():
        value = str(call.args.get(param) or "")
        choices = [options] if isinstance(options, str) else options
        if not any(c in value for c in choices):
            return False
    return True


def language(text: str) -> str | None:
    """中文字比英文字母多就是 zh，反過來是 en；都沒有時無法判斷。"""
    cjk, latin = len(_CJK.findall(text)), len(_LATIN.findall(text))
    if cjk == latin == 0:
        return None
    return "zh" if cjk * 3 >= latin else "en"


def _resolve(sample: Sample, calls: Sequence[Call]) -> tuple[list[Call], bool]:
    """`tool_search` 找到題目期待的工具時，當成用了那個工具（參數下一步才填，不檢查）。

    先載入這題可以用的 Skill 也一樣。回傳（換算後的呼叫, 有沒有經過搜尋或 Skill）。
    缺工具的題目先找找看再說做不到是合理的，不算錯（#248）。
    """
    used: list[Call] = []
    searched = False
    for c in calls:
        if c.name in IGNORED or (c.name == SEARCH and sample.kind == "missing"):
            continue
        if c.name == USE_SKILL and c.args.get("name") in sample.skills:
            used += [Call(n, {}) for n in sample.expect]
            searched = True
            continue
        hits = [n for n in c.found if n in sample.expect] if c.name == SEARCH else []
        if hits:
            used += [Call(n, {}) for n in dict.fromkeys(hits)]
            searched = True
        else:
            used.append(c)
    return used, searched


def grade(sample: Sample, calls: Sequence[Call], text: str) -> str | None:
    """通過時回傳 None，否則回傳原因。"""
    used, searched = _resolve(sample, calls)
    if not sample.expect:
        if used:
            return f"不該用工具，卻用了 {', '.join(c.name for c in used)}"
        if sample.lang and language(text) not in (sample.lang, None):
            return f"回答語言不是 {sample.lang}"
        return None
    if not used:
        return "該用工具，卻直接回答"
    if any(c.name in sample.expect for c in used):
        # 已經直接用了期待的工具：同時搜尋是先載入下一步要用的工具（例如做成檔案），不算錯
        used = [c for c in used if c.name != SEARCH]
    elif any(c.name == SEARCH for c in used):
        return f"tool_search 沒有找到 {', '.join(sample.expect)}"
    extra = sorted({c.name for c in used} - set(sample.expect) - set(sample.allow))
    if extra:
        return f"用了不該用的 {', '.join(extra)}"
    if searched:  # 次數與參數要等工具載入之後的下一步才看得到
        return None
    if sum(c.name in sample.expect for c in used) < sample.calls:
        return f"呼叫次數少於 {sample.calls}"
    if sample.all and set(sample.expect) - {c.name for c in used}:
        return f"少了 {', '.join(sorted(set(sample.expect) - {c.name for c in used}))}"
    for tool, wanted in sample.args.items():
        if not any(c.name == tool and _matches(c, wanted) for c in used):
            return f"{tool} 的參數不對"
    return None
