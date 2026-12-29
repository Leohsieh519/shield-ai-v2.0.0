"""一次讀一段很長的內容，或挑出和問題有關的段落（#626）。`fetch_url`、`read_attachment`、
`web_search` 共用。

- 用程式比對文字，不另外呼叫模型。給開頭、章節標題、最相關的幾段，每段附上位置，
  不夠時可以從那裡接著讀。
- 整份都有的詞分數低、少見的詞分數高。英文比對字根（marriage 找得到 married），
  中文沒有空格，兩個字一組比對。
"""

import asyncio
import math
import re
from collections.abc import Set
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
BRIEF_PASSAGE_CHARS = 400
BRIEF_OUTLINE_CHARS = 300
"""一次搜尋要放好幾頁，每頁只有一兩千字：段落和章節標題都要短一點才放得下答案。"""
MAX_LEAD_AT = 1500
"""正文的大標題在這個位置以前才算文章的開頭。"""
MAX_TITLE_CHARS = 80
MIN_SCORE_SHARE = 0.25
"""分數不到最高分的這個比例就不給。"""
LINKED_WEIGHT = 0.2
"""一段過半是連結（延伸閱讀、熱門文章）時分數剩幾成：標題裡關鍵字很多，會擠掉正文。
不歸零，首頁這類整頁都是連結的才找得到。"""

_HEADING = re.compile(r"(#{1,6}) (.+)")
_PAGE_MARK = re.compile(r"〔[^〕]+〕")
"""PDF 的〔第 N 頁〕、〔投影片 N〕、〔工作表 N：名稱〕。"""
_SENTENCE_END = re.compile(r"(?<=[。！？])|(?<=[.!?] )")
_CJK = "\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af"
_WORD = re.compile(rf"[{_CJK}]+|[^\W_{_CJK}]+")
_LIST_MARK = re.compile(r"^(?:#{1,6} |- |\d+[.、]? )")
_TAGS = re.compile(r"(?:#[^\s#]+ ?)+")
_LETTER = rf"[^\W_{_CJK}]"
_START = rf"(?<!{_LETTER})"
_END = rf"(?!{_LETTER})"
"""前後不是英文字母或數字；`wait_for` 的底線算分隔，中文也算：「用Python開發」沒有空格。"""
_QUESTION_WORDS = re.compile(
    "為什麼|是什麼|什麼|怎麼|如何|多少|哪些|哪個|哪裡|誰|嗎|呢|"
    r"\b(?!(?:WHO|IT)\b)(?i:a|an|and|are|at|by|did|do|does|for|from|how|in|is|it|of|on|or|the|to|"
    r"was|were|what|when|where|which|who|why|with)\b"
)
"""大寫的 WHO、IT 是縮寫，不是問句的字。"""


@dataclass(slots=True)
class _Passage:
    start: int
    text: str
    section: str
    titled: bool = False
    """從章節標題或頁首開始。"""
    score: float = 0


async def read_part(
    text: str, offset: int, find: str = "", size: int = PAGE_CHARS, links: Set[str] = frozenset()
) -> tuple[str, str]:
    """回傳 `(內容, 要告訴模型的說明)`；`find` 只在內容超過一段、從頭讀的時候有用。
    `links` 是網頁上整行都是連結的那幾行。"""
    missing = ""
    if find and not offset and len(text) > PAGE_CHARS:
        if found := await asyncio.to_thread(find_passages, text, find, PAGE_CHARS, links=links):
            note = f"全文共 {len(text)} 字，這裡只有開頭和相關的段落；要接著讀就用上面的 offset"
            return found, note
        missing = "找不到相關的段落，先給開頭；可以換成內容裡會用的說法再找。"
    page = text[offset : offset + size]
    end = offset + len(page)
    if end >= len(text):
        return page, ""
    note = f"全文共 {len(text)} 字，這裡是第 {offset}–{end} 字；用 offset={end} 讀下一段"
    return page, missing + note


def find_passages(
    text: str, query: str, limit: int, *, brief: bool = False, links: Set[str] = frozenset()
) -> str:
    """回傳最多 `limit` 字；沒有符合的段落時是空字串。大的內容要幾百毫秒以上的 CPU。"""
    passages, headings = _split(text, BRIEF_PASSAGE_CHARS if brief else PASSAGE_CHARS)
    found = scores([f"{p.section}\n{p.text}" for p in passages], query)
    for passage, score in zip(passages, found, strict=True):
        linked = score > 0 and _link_share(passage.text, links) > 0.5
        passage.score = score * LINKED_WEIGHT if linked else score
    best = max((p.score for p in passages), default=0)
    if not best:
        return ""
    if brief:
        opening = [_lead(passages, headings)]
        sections = [heading for heading in headings if heading[1] > opening[0].start]
        outline = _outline(sections, BRIEF_OUTLINE_CHARS)
    else:
        opening = [p for p in passages if p.start < OPENING_CHARS]
        outline = _outline(headings, MAX_OUTLINE_CHARS)
    shown = [f"〔開頭〕\n{''.join(p.text for p in opening).strip()}"]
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
        if passage.start > opening[-1].start:
            chosen[passage.start] = block
    return "\n\n".join([*shown, *(chosen[start] for start in sorted(chosen))])


def _link_share(text: str, links: Set[str]) -> float:
    """整行都是連結的佔幾成的字，`#標籤#標籤` 也算；日期、編號這些沒有字的行不算。"""
    linked = total = 0
    for line in text.splitlines():
        line = _LIST_MARK.sub("", line.strip())
        if _WORD.search(line) and not line[0].isdigit():
            total += len(line)
            linked += len(line) if line in links or _TAGS.fullmatch(line) else 0
    return linked / total if total else 0.0


def _lead(passages: list[_Passage], headings: list[tuple[int, int, str]]) -> _Passage:
    """文章真正開始的那一段：網頁標題（第一個 `#`）和正文的大標題之間常是選單、日期這些。"""
    titles = [at for level, at, _ in headings if level == 1]
    if len(titles) > 1 and titles[1] <= MAX_LEAD_AT:
        return next((p for p in passages if p.start == titles[1]), passages[0])
    return passages[0]


def _split(text: str, size: int) -> tuple[list[_Passage], list[tuple[int, int, str]]]:
    """切成大約 `size` 字的段落；另外回傳章節標題 `(層級, 位置, 標題)`。"""
    passages: list[_Passage] = []
    headings: list[tuple[int, int, str]] = []
    lines = text.splitlines(keepends=True)
    section, at = "", 0
    for index, line in enumerate(lines):
        mark, title = None, False
        heading = _HEADING.fullmatch(line.strip())
        # 程式碼的註解（`# 說明`）下一行就是程式，標題後面有空行
        if heading and (index + 1 == len(lines) or not lines[index + 1].strip()):
            title = len(heading[1]) == 1 and at <= MAX_LEAD_AT
            # 整頁的標題不算章節：不然底下每一段都和標題一樣有關
            section = "" if title else heading[2]
            headings.append((len(heading[1]), at, heading[2]))
        elif mark := _PAGE_MARK.match(line):
            section = mark[0].strip("〔〕")
        titled = bool(heading or mark)
        if not passages:
            split = True
        elif titled:
            short = passages[-1].titled and len(passages[-1].text) < MIN_PASSAGE_CHARS
            split = title or not short
        else:
            split = len(passages[-1].text) + len(line) > size
        if split:
            passages.append(_Passage(at, "", section, titled))
        for piece in _SENTENCE_END.split(line) if len(line) > size else [line]:
            for start in range(0, len(piece), size):
                part = piece[start : start + size]
                if len(passages[-1].text) + len(part) > size and passages[-1].text:
                    passages.append(_Passage(at, "", section))
                passages[-1].text += part
                at += len(part)
    return passages, headings


def _outline(headings: list[tuple[int, int, str]], limit: int) -> str:
    for deepest in range(6, 0, -1):
        shown = "\n".join(
            f"{'  ' * (level - 1)}{title[:MAX_TITLE_CHARS]}：{at}"
            for level, at, title in headings
            if level <= deepest
        )
        if len(shown) <= limit:
            return shown
    return ""


def _patterns(query: str) -> list[re.Pattern[str]]:
    terms: dict[str, None] = {}
    for word in _WORD.findall(_plain(_QUESTION_WORDS.sub(" ", query))):
        if re.match(f"[{_CJK}]", word):
            pairs = [word[at : at + 2] for at in range(len(word) - 1)] or [word]
            terms.update(dict.fromkeys(pairs))
        elif len(word) <= 5 or word.isdigit():
            terms[rf"{_START}{word}(?:e?s)?{_END}"] = None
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
