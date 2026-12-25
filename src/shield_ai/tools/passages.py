"""一次讀一段很長的內容，或挑出和問題有關的段落（#626）。`fetch_url` 和 `read_attachment` 共用。

- 用程式比對文字，不另外呼叫模型。給開頭、章節標題、最相關的幾段，每段附上位置，
  不夠時可以從那裡接著讀。
- 整份都有的詞分數低、少見的詞分數高。英文比對字根（marriage 找得到 married），
  中文沒有空格，兩個字一組比對。
"""

import asyncio
import math
import re
from dataclasses import dataclass

PAGE_CHARS = 8000
"""每次回傳的字數。"""
MAX_FIND_CHARS = 200
PASSAGE_CHARS = 600
"""一段大約幾個字。"""
MIN_PASSAGE_CHARS = 200
"""連續幾個很短的章節併在一起，到這個字數才分開：惡意網頁塞滿標題時段數也不會太多。"""
OPENING_CHARS = 600
"""開頭至少給幾個字。"""
MAX_OUTLINE_CHARS = 1500
"""章節標題最多幾個字，超過就先拿掉最小的標題。"""
MAX_TITLE_CHARS = 80
MIN_SCORE_SHARE = 0.25
"""分數不到最高分的這個比例就不給。"""

_HEADING = re.compile(r"(#{1,6}) (.+)")
_PAGE_MARK = re.compile(r"〔[^〕]+〕")
"""PDF 的〔第 N 頁〕、〔投影片 N〕、〔工作表 N：名稱〕。"""
_SENTENCE_END = re.compile(r"(?<=[。！？])|(?<=[.!?] )")
_CJK = "\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af"
_WORD = re.compile(rf"[{_CJK}]+|[^\W_{_CJK}]+")
_START = r"(?<![^\W_])"
"""前面不是字母或數字；`wait_for` 的底線算分隔。"""
_QUESTION_WORDS = re.compile(
    "為什麼|是什麼|什麼|怎麼|如何|多少|哪些|哪個|哪裡|誰|嗎|呢|"
    r"\b(?:a|an|and|are|at|by|did|do|does|for|from|how|in|is|it|of|on|or|the|to|"
    r"was|were|what|when|where|which|who|why|with)\b"
)


@dataclass(slots=True)
class _Passage:
    start: int
    text: str
    section: str
    titled: bool = False
    """從章節標題或頁首開始。"""
    score: float = 0


async def read_part(
    text: str, offset: int, find: str = "", size: int = PAGE_CHARS
) -> tuple[str, str]:
    """回傳 `(內容, 要告訴模型的說明)`；`find` 只在內容超過一段、從頭讀的時候有用。"""
    missing = ""
    if find and not offset and len(text) > PAGE_CHARS:
        if found := await asyncio.to_thread(find_passages, text, find, PAGE_CHARS):
            note = f"全文共 {len(text)} 字，這裡只有開頭和相關的段落；要接著讀就用上面的 offset"
            return found, note
        missing = "找不到相關的段落，先給開頭；可以換成內容裡會用的說法再找。"
    page = text[offset : offset + size]
    end = offset + len(page)
    if end >= len(text):
        return page, ""
    note = f"全文共 {len(text)} 字，這裡是第 {offset}–{end} 字；用 offset={end} 讀下一段"
    return page, missing + note


def find_passages(text: str, query: str, limit: int) -> str:
    """回傳最多 `limit` 字；沒有符合的段落時是空字串。大的內容要幾百毫秒以上的 CPU。"""
    passages, outline = _split(text)
    found = scores([f"{p.section}\n{p.text}" for p in passages], query)
    for passage, score in zip(passages, found, strict=True):
        passage.score = score
    best = max((p.score for p in passages), default=0)
    if not best:
        return ""
    opening = "".join(p.text for p in passages if p.start < OPENING_CHARS)
    shown = [f"〔開頭〕\n{opening.strip()}"]
    if outline:
        shown.append("〔章節，後面是 offset〕\n" + outline)
    left = limit - sum(len(block) + 2 for block in shown)
    chosen: dict[int, str] = {}
    for passage in sorted(passages, key=lambda p: -p.score):
        section = f"，{passage.section[:MAX_TITLE_CHARS]}" if passage.section else ""
        block = f"〔offset={passage.start}{section}〕\n{passage.text.strip()}"
        left -= len(block) + 2
        if passage.score < best * MIN_SCORE_SHARE or left < 0:
            break
        if passage.start >= OPENING_CHARS:
            chosen[passage.start] = block
    return "\n\n".join([*shown, *(chosen[start] for start in sorted(chosen))])


def _split(text: str) -> tuple[list[_Passage], str]:
    """切成段落；另外回傳章節標題的清單。"""
    passages: list[_Passage] = []
    headings: list[tuple[int, int, str]] = []
    lines = text.splitlines(keepends=True)
    section, at = "", 0
    for index, line in enumerate(lines):
        mark = None
        heading = _HEADING.fullmatch(line.strip())
        # 程式碼的註解（`# 說明`）下一行就是程式，標題後面有空行
        if heading and (index + 1 == len(lines) or not lines[index + 1].strip()):
            section = heading[2]
            headings.append((len(heading[1]), at, section))
        elif mark := _PAGE_MARK.match(line):
            section = mark[0].strip("〔〕")
        titled = bool(heading or mark)
        if not passages:
            split = True
        elif titled:
            split = not passages[-1].titled or len(passages[-1].text) >= MIN_PASSAGE_CHARS
        else:
            split = len(passages[-1].text) + len(line) > PASSAGE_CHARS
        if split:
            passages.append(_Passage(at, "", section, titled))
        for piece in _SENTENCE_END.split(line) if len(line) > PASSAGE_CHARS else [line]:
            for start in range(0, len(piece), PASSAGE_CHARS):
                part = piece[start : start + PASSAGE_CHARS]
                if len(passages[-1].text) + len(part) > PASSAGE_CHARS and passages[-1].text:
                    passages.append(_Passage(at, "", section))
                passages[-1].text += part
                at += len(part)
    return passages, _outline(headings)


def _outline(headings: list[tuple[int, int, str]]) -> str:
    for deepest in range(6, 0, -1):
        shown = "\n".join(
            f"{'  ' * (level - 1)}{title[:MAX_TITLE_CHARS]}：{at}"
            for level, at, title in headings
            if level <= deepest
        )
        if len(shown) <= MAX_OUTLINE_CHARS:
            return shown
    return ""


def _patterns(query: str) -> list[re.Pattern[str]]:
    terms: dict[str, None] = {}
    for word in _WORD.findall(_QUESTION_WORDS.sub(" ", _plain(query))):
        if re.match(f"[{_CJK}]", word):
            pairs = [word[at : at + 2] for at in range(len(word) - 1)] or [word]
            terms.update(dict.fromkeys(pairs))
        elif len(word) <= 5 or word.isdigit():
            terms[rf"{_START}{word}(?:e?s)?(?![^\W_])"] = None
        else:  # 字尾會變：economic、economy
            terms[rf"{_START}{word[: max(5, len(word) - 3)]}"] = None
    return [re.compile(term) for term in terms]


def scores(texts: list[str], query: str) -> list[float]:
    """每一段和 `query` 有多相關；完全沒有相同的詞是 0。"""
    texts = [_plain(text) for text in texts]
    totals = [0.0] * len(texts)
    for pattern in _patterns(query):
        counts = [len(pattern.findall(text)) for text in texts]
        having = sum(map(bool, counts))
        if having:
            weight = math.log(1 + (len(texts) - having + 0.5) / (having + 0.5))
            for index, count in enumerate(counts):
                totals[index] += weight * count / (count + 1)
    return totals


def _plain(text: str) -> str:
    return text.lower().replace("臺", "台")
