"""回合內壓縮（#259 C2、09 §3.3）：context 快滿時，把較早步驟的工具結果換成一行。

不另外呼叫模型做摘要，照「可還原壓縮」的做法：留下網址與來源，模型需要時自己再查一次。
最近幾步的工具結果與使用者的回答（`ask_user`）不動。原本含有外部內容的，
壓縮後的那一行仍包在 `<untrusted_content>` 裡（網址、開頭的文字都來自外部）。
"""

import html
import re
from dataclasses import replace

from shield_ai.agent.ask_user import ASK_USER
from shield_ai.inputs.links import find_links
from shield_ai.providers.base import Message
from shield_ai.tools.base import wrap_untrusted

CONTEXT_TOKENS = 64_000
"""全域的 context 上限（09 §3.3）。"""
THRESHOLD = 0.8
"""上一步的輸入超過上限的這個比例就壓縮。"""
KEEP_STEPS = 2
"""最近這麼多步的工具結果不壓縮。"""
MIN_CHARS = 500
"""比這短的工具結果不壓縮：省不了多少，反而丟掉內容。"""
EXCERPT_CHARS = 200
MAX_URLS = 5
MARK = "〔已壓縮"

_UNTRUSTED_RE = re.compile(r'<untrusted_content source="([^"]*)">\n')


def needs_compaction(input_tokens: int, limit: int = CONTEXT_TOKENS) -> bool:
    return input_tokens >= limit * THRESHOLD


def _compacted(content: str) -> bool:
    """已經壓縮過：標記在開頭，或在 `<untrusted_content>` 標籤之後（來源網址可能很長）。"""
    wrapped = _UNTRUSTED_RE.match(content)
    return (content[wrapped.end() :] if wrapped else content).startswith(MARK)


def _shrink(content: str) -> str:
    wrapped = _UNTRUSTED_RE.match(content)
    # 不可信的區塊也可能在中間（`recall` 的回顧接在記憶後面）：整則都當成不可信
    untrusted = wrapped or _UNTRUSTED_RE.search(content)
    urls = find_links(content)[:MAX_URLS]
    if urls:
        kept = "來源：" + "、".join(urls)
    else:
        body = content[wrapped.end() :] if wrapped else content
        kept = f"開頭：{body[:EXCERPT_CHARS]}…"
    note = f"{MARK}：原本 {len(content):,} 字；需要時重新讀取〕\n{kept}"
    if untrusted is None:
        return note
    return wrap_untrusted(note, source=html.unescape(untrusted.group(1)))


def compact(messages: list[Message], *, keep_steps: int = KEEP_STEPS) -> int:
    """原地壓縮 `messages`，回傳壓縮了幾則工具結果。"""
    steps = [i for i, m in enumerate(messages) if m.role == "assistant" and m.tool_calls]
    if len(steps) <= keep_steps:
        return 0
    boundary = steps[-keep_steps]
    # 使用者的回答沒辦法「重新讀取」，再問一次也違反提問規則
    answers = {c.id for m in messages for c in m.tool_calls if c.name == ASK_USER}
    count = 0
    for i, m in enumerate(messages[:boundary]):
        if m.role != "tool" or m.tool_call_id in answers:
            continue
        if len(m.content) < MIN_CHARS or _compacted(m.content):
            continue
        messages[i] = replace(m, content=_shrink(m.content))
        count += 1
    return count
