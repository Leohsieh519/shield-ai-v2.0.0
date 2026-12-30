"""`fetch_url`：抓一個已知網址的內容，轉成文字（docs/06-skills-extensions-tools.md §2.3）。

- 一律經過 netguard（擋內網、8 MB、15 秒）。
- HTML 用標準函式庫 `html.parser` 串流轉文字，不建 DOM、不新增相依（主機磁碟很小，09 §2）。
- 網頁只留正文：不讀選單，有 `<main>` 時只讀它；判斷不出正文時給整頁（#626）。
- `links=true` 列出網頁上的連結，模型自己決定要點進哪幾個；不自動抓整個網站（#626）。
- PDF、Office 檔案和使用者附上的檔案用同一套讀法。
- 只回傳一段文字，後面的內容用 `offset` 讀，或用 `find` 挑出有關的段落（#626）。
- 同一回合裡讀過的放在 `PageCache`，不用重抓；網站擋掉自動讀取時，用搜尋順便拿到的全文（#623）。
- 不是這一回合搜尋找到的網址要審查內容，擋下或審查無法使用時不交給模型（#691）。
- 結果是外部內容，一律包成 `untrusted`（01 §6.3）。錯誤都變成工具結果，讓模型自己決定下一步。
"""

import asyncio
import re
from dataclasses import dataclass, field, replace
from enum import IntEnum
from html.parser import HTMLParser
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urldefrag, urljoin

import aiohttp
from pydantic import BaseModel, Field

from shield_ai.inputs.files import MAX_BYTES, decode_legacy, to_input_file
from shield_ai.inputs.hyperlinks import MAX_URL_CHARS, LinkTargets
from shield_ai.inputs.superscript import superscript
from shield_ai.safety import netguard
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.builtin.mathml import MathReader
from shield_ai.tools.pages import Page, PageCache
from shield_ai.tools.passages import MAX_FIND_CHARS, PAGE_CHARS, read_part, scores
from shield_ai.tools.reviewing import TELL_USER, LinkReview
from shield_ai.tools.sites import BLOCKED_NOTE, SiteOrderSource, no_order

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

THIN_TEXT_CHARS = 200
"""HTML 轉出來的文字少於這個字數時，提示可能是 JavaScript 渲染的頁面。"""

MIN_MAIN_CHARS = 500
"""正文少於這個字數、又不到原本的一半時，多半是判斷錯了，改給範圍大一點的內容。"""

MAX_LINKS = 1000
"""一頁最多記幾個連結。"""
MAX_LINK_TEXT = 100
INDEX_LINK_SHARE = 0.45
"""連結的文字佔正文這個比例以上，多半是首頁、列表，提示可以列出連結。
短的新聞下面接很長的「延伸閱讀」時也會超過，所以提示不能說它不是文章。"""

_TEXT_TYPES = {"application/json", "application/xml", "application/xhtml+xml"}
_TEXT_SUFFIXES = ("+xml", "+json")
"""結構化後綴（RFC 6839）：RSS `application/rss+xml`、JSON-LD `application/ld+json` 等。"""
_SKIP_TAGS = {"script", "style", "noscript", "template", "svg"}
_BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt", "figcaption",
    "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "legend", "li", "main",
    "nav", "ol", "option", "p", "pre", "section", "summary", "table", "tr", "ul",
}  # fmt: skip
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_CHROME_ROLES = {"contentinfo", "navigation", "search"}
MAX_REGION_DEPTH = 50
"""選單、正文這些區塊最多記幾層；惡意網頁疊很多層時不能拖慢 bot。"""
_STRUCK_TAGS = {"del", "s", "strike"}
_RUBY_TAGS = {"rt", "rp"}
"""注音、振假名與它的括號：和 Word 一樣不讀，不然會和本文黏在一起。"""
MAX_TABLE_DEPTH = 10
"""每一層表格都要重組一次內容；惡意網頁疊很多層時不能拖慢 bot。"""
MAX_COLSPAN = 50
MAX_REPEATED_CHARS = 100
"""往下合併的儲存格，內容不超過這個字數才在每一列重複。"""
MAX_FILLED_CHARS = 100_000
"""整頁為合併儲存格補上的字數上限：惡意網頁寫很大的 `rowspan`、`colspan` 時不能撐爆記憶體。"""
_KEEP_SPACE = "\0"
"""`<pre>` 裡的空白先換成這個字元，收合連續空白時才不會被拿掉。"""
_CELL_BREAK = "\1"
"""儲存格裡 `_CELL_BREAK_TAGS` 的換行先換成這個字元，一列結束時才決定。"""
_CELL_BREAK_TAGS = {"br", "div", "li", "ol", "p", "ul"}
_SHOWN_LINK = re.compile(r"（https?://[^）]*）")
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_\-]+)""", re.IGNORECASE)
_CHARSET_ALIASES = {"big5": "cp950", "gb2312": "gb18030", "gbk": "gb18030"}
"""網頁宣告的編碼和瀏覽器一樣用擴充的版本解讀：Python 的 `big5` 沒有「碁」，`gb2312` 沒有「镕」。"""
_BLOCKED_STATUS = {401, 403, 429, 503}


class FetchUrlArgs(BaseModel):
    url: str = Field(description="Full URL to read (http or https)")
    offset: int = Field(
        default=0,
        ge=0,
        description="Character offset to start from; use the value the previous result gives",
    )
    find: str = Field(
        default="",
        max_length=MAX_FIND_CHARS,
        description=(
            "What to look for on a long page: key words in the page's language, with synonyms. "
            "Gives the opening, section titles and matching passages"
        ),
    )
    links: bool = Field(
        default=False,
        description=(
            "List the links on the page instead of its text, to open articles from a homepage or "
            "an index; with find, only links whose title matches"
        ),
    )


class HtmlPage(NamedTuple):
    title: str
    text: str
    links: tuple[tuple[str, str], ...]
    """`(文字, 網址)`，正文裡的排在選單前面。"""
    link_chars: int
    """正文裡有多少字是連結。"""
    link_lines: frozenset[str]
    """整行都是連結的那幾行：延伸閱讀、熱門文章、選單。"""


class _Kind(IntEnum):
    """一段文字在網頁的哪一種區塊裡。"""

    OTHER = 0
    CHROME = 1
    """選單、頁尾。"""
    ARTICLE = 2
    MAIN = 3


@dataclass(slots=True)
class _Region:
    tag: str
    kind: _Kind
    depth: int = 1
    """還有幾個相同的標籤沒有結束。"""


@dataclass(slots=True)
class _Cell:
    colspan: int
    rowspan: int
    parts: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Table:
    row: list[_Cell] = field(default_factory=list)
    """目前這一列的儲存格。"""
    above: dict[int, tuple[int, str]] = field(default_factory=dict)
    """上面的列用 `rowspan` 佔住的欄位：第幾欄 → （還要佔幾列、內容）。"""


def _number(attrs: list[tuple[str, str | None]], name: str, default: int) -> int:
    value = (dict(attrs).get(name) or "").strip()
    return int(value) if re.fullmatch("-?[0-9]{1,6}", value) else default


def _span(attrs: list[tuple[str, str | None]], name: str) -> int:
    value = dict(attrs).get(name) or ""
    return max(1, int(value)) if re.fullmatch("[0-9]{1,5}", value) else 1


def _join(base: str, href: str) -> str:
    """完整的網址；空的、頁內的錨點與壞掉的（`http://[`）回傳空字串。"""
    href = href.strip()
    if not href or href.startswith("#"):
        return ""
    try:
        return urljoin(base, href).replace(" ", "%20")
    except ValueError:
        return ""


def _shown_length(text: str) -> int:
    """儲存格的字數，補上的網址不算：有連結的課表照樣排成一行。"""
    return len(_SHOWN_LINK.sub("", text))


class _TextExtractor(HTMLParser):
    """`<pre>` 保留縮排；表格一列的儲存格用 ` | ` 隔開，空的儲存格也留著位置。

    合併的儲存格：往下合併時每一列都補上內容，往右合併時補空格，欄位才對得到標題（#480）。
    """

    def __init__(self, url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._url = url
        """網頁的網址，用來補完相對連結。"""
        self._link: str | None = None
        """目前這個 `<a>` 的網址。"""
        self._link_text: list[str] = []
        self._targets = LinkTargets()
        self._links: list[tuple[_Kind, str, str]] = []
        """`(在哪一種區塊, 文字, 網址)`。"""
        self.link_lines: set[str] = set()
        self.parts: list[str] = []
        self._kinds = bytearray()
        """`parts` 每一段的 `_Kind`。"""
        self._regions: list[_Region] = []
        """外層到內層還沒結束的區塊。"""
        self._kind = _Kind.OTHER
        self._articles = 0
        """最外層的 `<article>` 有幾個。"""
        self.title = ""
        self._skip = 0
        self._in_title = False
        self._pre = 0
        self._sup = 0
        self._struck = 0
        self._ruby = False
        """在注音裡；`</rt>` 可以省略。"""
        self._math: MathReader | None = None
        self._after_math = False
        """上一個內容是公式。"""
        self._katex = 0
        """在 KaTeX 給畫面用的重複公式裡，`<span>` 的層數。"""
        self._lists: list[int | None] = []
        """外層到內層的清單，下一項的編號；沒有編號的清單是 None。"""
        self._marker = ""
        """這一項還沒寫出來的編號：等到有文字才寫，`<li><p>` 才不會斷成兩行。"""
        self._tables: list[_Table] = []
        """外層到內層的表格。"""
        self._filled = 0
        """為合併儲存格補上的字數。"""
        self._deeper = 0
        """超過 `MAX_TABLE_DEPTH` 的表格層數，內容併進最後一層。"""

    def _emit(self, text: str) -> None:
        row = next((table.row for table in reversed(self._tables) if table.row), None)
        if row is not None:
            row[-1].parts.append(text)
        else:
            self.parts.append(text)
            self._kinds.append(self._kind)

    def _region_kind(self, tag: str, attrs: list[tuple[str, str | None]]) -> _Kind:
        role = (dict(attrs).get("role") or "").strip().lower()
        if tag == "main" or role == "main":
            return _Kind.MAIN
        if tag == "article":
            return _Kind.ARTICLE
        # 正文裡的 `<footer>` 是文章自己的（作者、出處），要讀
        page_footer = tag == "footer" and self._kind == _Kind.OTHER
        chrome = tag == "nav" or page_footer or role in _CHROME_ROLES
        return _Kind.CHROME if chrome else _Kind.OTHER

    def _enter(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        kind = self._region_kind(tag, attrs)
        if kind == _Kind.OTHER or len(self._regions) >= MAX_REGION_DEPTH:
            same = next((r for r in reversed(self._regions) if r.tag == tag), None)
            if same is not None:
                same.depth += 1
            return
        if kind == _Kind.ARTICLE and self._kind != _Kind.ARTICLE:
            self._articles += 1
        self._regions.append(_Region(tag, kind))
        self._set_kind()

    def _leave(self, tag: str) -> None:
        for at in range(len(self._regions) - 1, -1, -1):
            region = self._regions[at]
            if region.tag == tag:
                region.depth -= 1
                if not region.depth:
                    del self._regions[at:]  # 裡面忘了寫結束標籤的一起結束
                    self._set_kind()
                return

    def _set_kind(self) -> None:
        kinds = [region.kind for region in self._regions]
        if not kinds:
            self._kind = _Kind.OTHER
        elif kinds[-1] == _Kind.CHROME:
            self._kind = _Kind.CHROME
        else:  # 選單忘了寫結束標籤時，裡面的 `<main>` 照樣算正文
            self._kind = _Kind.MAIN if _Kind.MAIN in kinds else _Kind.ARTICLE

    def main(self) -> tuple[str, tuple[tuple[str, str], ...], int]:
        """只留正文；判斷不出來時依序放寬成去掉選單的內容、整頁。連結全部都要，正文的在前面。"""
        sizes = dict.fromkeys(_Kind, 0)
        for part, kind in zip(self.parts, self._kinds, strict=True):
            sizes[_Kind(kind)] += len(part.strip())
        main = _Kind.MAIN
        if not sizes[main] and self._articles == 1:  # 好幾篇時是列表，整頁都要
            main = _Kind.ARTICLE
        kept: set[int] = set(_Kind)
        total = sum(sizes.values())
        for wanted in ({_Kind.OTHER, _Kind.ARTICLE, _Kind.MAIN}, {main}):
            size = sum(sizes[kind] for kind in wanted)
            # 只有一篇 `<article>` 時它可能只是相關文章，要佔一半以上才算
            if size * 2 < total and (size < MIN_MAIN_CHARS or wanted == {_Kind.ARTICLE}):
                break
            kept, total = set(wanted), size
        text = "".join(p for p, k in zip(self.parts, self._kinds, strict=True) if k in kept)
        links = self._unique(sorted(self._links, key=lambda link: link[0] not in kept))
        return text, links, sum(len(label) for kind, label, _ in self._links if kind in kept)

    def _unique(self, links: list[tuple[_Kind, str, str]]) -> tuple[tuple[str, str], ...]:
        """同一個網址只留文字最長的：標題、縮圖、「繼續閱讀」常連到同一篇。"""
        here, texts = urldefrag(self._url)[0], dict[str, str]()
        for _, text, link in links:
            target = urldefrag(link)[0]
            web = target.startswith(("http://", "https://")) and len(target) <= MAX_URL_CHARS
            if not text or not web or target == here:
                continue
            if target in texts or len(texts) < MAX_LINKS:
                texts[target] = max(texts.get(target, ""), text[:MAX_LINK_TEXT], key=len)
        return tuple((text, target) for target, text in texts.items())

    def _break(self, tag: str) -> None:
        if self._link is not None:
            self._link_text.append(_CELL_BREAK)  # 標題和摘要各自一段
        in_cell = any(table.row for table in self._tables)
        self._emit(_CELL_BREAK if tag in _CELL_BREAK_TAGS and in_cell and not self._pre else "\n")

    def _end_row(self) -> None:
        """一列結束：單行的儲存格排成一行；格子裡有段落的（排版用的表格）照樣分行。

        格子都很短、只用 `_CELL_BREAK_TAGS` 換行的（課表、門診表）也排成一行，
        欄位才對得到標題（#513、#516）。
        """
        if not self._tables or not self._tables[-1].row:
            return
        table = self._tables[-1]
        row, table.row = table.row, []
        texts = ["".join(cell.parts).strip() for cell in row]
        # 整列只有一格時沒有欄位要對，保留原本的換行
        short = (len(row) > 1 or bool(table.above)) and all(
            _shown_length(text) <= MAX_REPEATED_CHARS and "\n" not in text for text in texts
        )
        texts = [text.replace(_CELL_BREAK, " " if short else "\n").strip() for text in texts]
        aligned = self._align(table, row, texts)
        if any("\n" in text for text in texts):
            self._emit("\n\n".join(texts))
        elif any(texts):
            self._emit(" | ".join(aligned))

    def _align(self, table: _Table, row: list[_Cell], texts: list[str]) -> list[str]:
        """補上合併儲存格佔住的欄位，並記下這一列往下佔的。"""
        above, table.above = table.above, {}
        cells: dict[int, str] = {}
        column = 0

        for cell, text in zip(row, texts, strict=True):
            while column in above:
                column += 1
            cells[column] = text
            if cell.rowspan > 1:
                for at in range(column, column + cell.colspan):
                    # 長的多半是說明或排版用的大格子，不重複，只留位置
                    short = len(text) <= MAX_REPEATED_CHARS and "\n" not in text
                    shown = text if at == column and short else ""
                    table.above[at] = (cell.rowspan - 1, shown)
            column += cell.colspan
        for at, (left, text) in above.items():
            cells.setdefault(at, text)
            if left > 1:
                table.above.setdefault(at, (left - 1, text))
        filled = [cells.get(at, "") for at in range(max(cells) + 1)]
        self._filled += sum(map(len, filled)) - sum(map(len, texts)) + len(filled) - len(texts)
        if self._filled > MAX_FILLED_CHARS:
            table.above = {}
            return texts
        return filled

    def _start_link(self, href: str) -> None:
        self._end_link()  # `</a>` 沒有寫時
        self._link = _join(self._url, href)

    def _end_link(self) -> None:
        """看不出目的地的連結（「這裡」）和檔案，在文字後面補上網址；其他的只留文字。"""
        link, self._link = self._link, None
        lines = [" ".join(s.split()) for s in "".join(self._link_text).split(_CELL_BREAK)]
        self._link_text = []
        text = " ".join(filter(None, lines))
        if link:
            self._links.append((self._kind, text, link))
            if len(self.link_lines) < MAX_LINKS:
                self.link_lines.update(line for line in lines if len(line) <= MAX_LINK_TEXT)
            if suffix := self._targets.suffix(text, link):
                self._emit(suffix)

    def _end_math(self) -> None:
        if self._math is not None:
            math, self._math = self._math, None
            self.handle_data(math.result())
            self._after_math = True

    def _start_item(self, attrs: list[tuple[str, str | None]]) -> None:
        self._marker = ""
        if self._lists and (following := self._lists[-1]) is not None:
            number = _number(attrs, "value", following)
            self._lists[-1] = number + 1
            self._marker = f"{number}. "

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _BLOCK_TAGS or tag in ("td", "th"):
            self._end_math()  # 沒有寫 `</math>`、`</span>` 時，後面的內容照樣要讀
            self._katex = 0
        if self._math is not None:
            self._math.start(tag, attrs)
        elif tag == "math":
            self._math = MathReader(attrs)
        elif tag == "span":
            repeated = self._after_math and "katex-html" in (dict(attrs).get("class") or "").split()
            if self._katex or repeated:
                self._katex += 1
        elif tag == "title":
            self._in_title = not self._skip  # 內嵌 SVG 圖示也有 `<title>`，不是網頁的標題
        elif tag in _SKIP_TAGS:
            self._skip += 1
        elif tag == "sup":
            self._sup += 1
        elif tag in _STRUCK_TAGS:
            self._struck += 1
        elif tag in _RUBY_TAGS:
            self._ruby = True
        elif tag == "rb":
            self._ruby = False
        elif tag == "a":
            self._start_link(dict(attrs).get("href") or "")
        elif tag == "base":
            self._url = _join(self._url, dict(attrs).get("href") or "") or self._url
        elif tag == "input":
            box = dict(attrs)
            if (box.get("type") or "").lower() == "checkbox" and "disabled" in box:
                # 不能點的是待辦清單（GitHub、HackMD）；能點的是表單，不讀
                self.handle_data("☑ " if "checked" in box else "☐ ")
        elif tag in ("td", "th"):
            if self._tables:
                # 超過補字上限之後照原本的格子排
                fill = self._filled <= MAX_FILLED_CHARS
                colspan = min(_span(attrs, "colspan"), MAX_COLSPAN) if fill else 1
                rowspan = _span(attrs, "rowspan") if fill else 1
                self._filled += colspan - 1
                self._tables[-1].row.append(_Cell(colspan, rowspan))
        elif tag in _BLOCK_TAGS:
            self._enter(tag, attrs)
            self._ruby = False  # 沒有寫 `</ruby>` 時，後面的段落照樣要讀
            if tag == "tr":
                self._end_row()  # `</tr>` 可以省略
            self._break(tag)
            if tag == "table":
                if len(self._tables) < MAX_TABLE_DEPTH:
                    self._tables.append(_Table())
                else:
                    self._deeper += 1
            elif tag == "pre":
                self._pre += 1
            elif tag in ("ol", "ul"):
                numbered = tag == "ol" and "reversed" not in dict(attrs)
                self._lists.append(_number(attrs, "start", 1) if numbered else None)
            elif tag == "li":
                self._start_item(attrs)
            elif tag in _HEADINGS and not any(table.row for table in self._tables):
                self._marker += "#" * int(tag[1]) + " "  # 和 Word 的標題一樣用 Markdown

    def handle_endtag(self, tag: str) -> None:
        if tag == "math" or tag in _BLOCK_TAGS:
            self._end_math()
        if self._math is not None:
            self._math.end(tag)
        elif tag == "span":
            self._katex = max(0, self._katex - 1)
        elif tag == "title":
            self._in_title = False
        elif tag == "a":
            self._end_link()
        elif tag in _SKIP_TAGS:
            self._skip = max(0, self._skip - 1)
        elif tag == "sup":
            self._sup = max(0, self._sup - 1)
        elif tag in _STRUCK_TAGS:
            self._struck = max(0, self._struck - 1)
        elif tag in _RUBY_TAGS or tag == "ruby":
            self._ruby = False
        elif tag in _BLOCK_TAGS:
            if tag in ("tr", "table"):
                self._end_row()
            if tag == "table" and self._deeper:
                self._deeper -= 1
            elif tag == "table" and self._tables:
                self._tables.pop()
            elif tag == "pre":
                self._pre = max(0, self._pre - 1)
            elif tag in ("ol", "ul") and self._lists:
                self._lists.pop()
            elif tag == "li" or tag in _HEADINGS:
                self._marker = ""
            self._break(tag)
            self._leave(tag)

    def handle_data(self, data: str) -> None:
        if self._math is not None:
            self._math.data(data)
            return
        if self._katex:
            return
        self._after_math = False
        if self._in_title:
            self.title += data
            return
        if self._skip or self._ruby:
            return
        if self._link is not None:
            self._link_text.append(data)
        if self._marker and data.strip():
            self._emit(self._marker)
            self._marker = ""
            if not self._pre:
                data = data.lstrip()  # 原始碼在文字前面換行時，`#` 不能自己一行
        if self._struck and not self._pre and data.strip():
            # 原價、作廢的內容：和 Word 一樣標示出來（#503），前後的空白留在外面
            text = " ".join(data.split())
            before = data[: len(data) - len(data.lstrip())]
            after = data[len(data.rstrip()) :]
            data = f"{before}~~{text}~~{after}"
        if self._sup:
            self._emit(superscript(data))
        elif self._pre:
            self._emit(data.expandtabs(4).replace(" ", _KEEP_SPACE))
        elif any(table.row for table in self._tables):
            self._emit(" ".join(re.split(r"\s+", data)))  # 儲存格裡原始碼的換行只是空白
        else:
            self._emit(data)

    def close(self) -> None:
        super().close()
        self._end_math()
        self._end_link()
        while self._tables:  # 沒有寫 `</table>`
            self._end_row()
            self._tables.pop()


def html_to_text(html: str, url: str = "") -> HtmlPage:
    """連續空白收成一個（`<pre>` 除外），最多保留一個空行。

    `url` 是網頁的網址，用來補完相對連結。
    """
    parser = _TextExtractor(url)
    parser.feed(html)
    parser.close()
    main, links, link_chars = parser.main()
    lines = (" ".join(line.split()) for line in main.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    title = " ".join(parser.title.split())
    linked = frozenset(parser.link_lines)
    return HtmlPage(title, text.replace(_KEEP_SPACE, " "), links, link_chars, linked)


def decode_text(body: bytes) -> str:
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        pass
    match = _META_CHARSET.search(body[:4096])
    if match:
        charset = match[1].decode("ascii").lower()
        try:
            return body.decode(_CHARSET_ALIASES.get(charset, charset), errors="replace")
        except LookupError:
            pass
    # 沒有宣告編碼的舊網站，和附件一樣從內容分辨 Shift-JIS、Big5、GBK
    text = decode_legacy(body)
    return body.decode("utf-8", errors="replace") if text is None else text


def read_page(body: bytes, url: str) -> HtmlPage:
    """大網頁要花幾秒 CPU，呼叫端要用 `asyncio.to_thread` 執行。"""
    return html_to_text(decode_text(body), url)


def _is_text(content_type: str) -> bool:
    if content_type.startswith("text/") or content_type in _TEXT_TYPES:
        return True
    return content_type.startswith("application/") and content_type.endswith(_TEXT_SUFFIXES)


def _error(message: str) -> ToolResult:
    return ToolResult(message, is_error=True)


async def _load(session: aiohttp.ClientSession, url: str) -> Page | str:
    """抓一個網址；讀不到時回傳原因。"""
    try:
        result = await netguard.fetch(session, url, max_bytes=MAX_BYTES)
    except netguard.NetguardError as exc:
        return f"無法讀取這個網址：{exc}"
    except (aiohttp.ClientError, ValueError):
        return "無法連線到這個網址，請確認網址是否正確。"

    if result.status >= 400:
        hint = "，網站可能擋掉了自動讀取" if result.status in _BLOCKED_STATUS else ""
        return f"網站回應 HTTP {result.status}{hint}。"

    content_type = result.content_type
    if content_type in ("text/html", "application/xhtml+xml"):
        title, text, links, link_chars, link_lines = await asyncio.to_thread(
            read_page, result.body, result.url
        )
        note = ""
        if len(text) < THIN_TEXT_CHARS:
            note = "頁面文字很少，可能是靠 JavaScript 顯示內容的網頁，fetch_url 讀不到完整內容。"
        elif link_chars > len(text) * INDEX_LINK_SHARE:
            note = "這一頁有很多連結；上面沒有要的內容時，用 links=true 列出網址再打開。"
        return Page(result.url, f"# {title}\n\n{text}" if title else text, note, links, link_lines)
    if _is_text(content_type):
        return Page(result.url, decode_text(result.body))
    if content_type.startswith(("image/", "audio/", "video/")):
        return f"不支援讀取這種內容（{content_type}）。"
    # PDF、Office 檔案：和使用者附上的檔案同一套讀法（#623）
    file = await asyncio.to_thread(to_input_file, 0, url, result.body)
    if file.kind not in ("text", "pdf"):
        return f"不支援讀取這種內容（{content_type}）：{file.note}。"
    return Page(result.url, file.text, f"{file.note}。" if file.note else "")


def _list_links(links: tuple[tuple[str, str], ...], find: str) -> str:
    chosen, missing = links, ""
    if find:
        found = zip(scores([text for text, _ in links], find), links, strict=True)
        related = [(score, link) for score, link in found if score]
        chosen = tuple(link for _, link in sorted(related, key=lambda item: -item[0]))
        if not chosen:
            chosen, missing = links, "沒有標題相關的連結，照順序列出；"
    lines: list[str] = []
    left = PAGE_CHARS
    for text, url in chosen:
        line = f"- {text}：{url}"
        left -= len(line) + 1
        if left < 0:
            break
        lines.append(line)
    note = f"（{missing}這一頁共 {len(links)} 個連結，這裡列出 {len(lines)} 個。"
    if len(lines) < len(chosen):
        note += "要找其他的，用 find 說明要找什麼。"
    return "\n".join(lines) + f"\n\n{note}）"


async def open_page(
    session: aiohttp.ClientSession, pages: PageCache, session_id: str, url: str
) -> Page | str:
    """這一回合讀過的直接給，沒讀過的才抓；讀不到時回傳原因。`web_search` 也用。"""
    async with pages.lock(session_id, url):
        known = pages.get(session_id, url)
        if known is None or not known.fetched:
            loaded = await _load(session, url)
            if isinstance(loaded, str):
                if known is None:
                    return loaded
            # 比搜尋給的少很多時，多半是驗證頁或靠 JavaScript 顯示的網頁
            elif known is None or len(loaded.text) * 2 >= len(known.text):
                known = loaded
            else:
                known = replace(known, links=loaded.links)
            known = replace(known, fetched=True)  # 讀下一段時不用再試一次
            pages.put(session_id, url, known)
        return known


async def _fetch_url(
    session: aiohttp.ClientSession,
    pages: PageCache,
    site_order: SiteOrderSource,
    review: LinkReview | None,
    args: FetchUrlArgs,
    ctx: ToolContext,
) -> ToolResult:
    if review is not None and review.stopped(ctx, args.url):
        return _error(f"這個網頁的內容不符合使用規範，已停止讀取。{TELL_USER}")
    known = await open_page(session, pages, ctx.session_id, args.url)
    if isinstance(known, str):
        return _error(known)
    if args.links:
        if not known.links:
            return _error("這一頁沒有讀得到的連結。")
        listed = _list_links(known.links, args.find)
        if review is not None and (refused := await review.check(ctx, args.url, listed)):
            return _error(refused)
        return ToolResult.untrusted(listed, source=known.url, sources=(known.url,))
    page, note = await read_part(known.text, args.offset, args.find, links=known.link_lines)
    if args.offset and not page:
        return _error(f"offset 超過全文長度（共 {len(known.text)} 字）。")
    if page and review is not None and (refused := await review.check(ctx, args.url, page)):
        return _error(refused)
    notes = [known.note] if known.note else []
    if note:
        notes.append(f"{note}。")
    if (await site_order()).tier(known.url) == "blocked":
        notes.append(f"{BLOCKED_NOTE}。")
    if notes:
        page += "\n\n" + "\n".join(f"（{note}）" for note in notes)
    return ToolResult.untrusted(page, source=known.url, sources=(known.url,))


def make_fetch_url(
    session: aiohttp.ClientSession,
    pages: PageCache,
    site_order: SiteOrderSource = no_order,
    review: LinkReview | None = None,
) -> ToolSpec:
    """`session` 必須來自 `netguard.create_session()`，由呼叫端建立並負責關閉。

    `review` 是 None 時不審查（只限本機開發，和 `read_attachment` 一致）。
    """

    async def run(args: FetchUrlArgs, ctx: ToolContext) -> ToolResult:
        return await _fetch_url(session, pages, site_order, review, args, ctx)

    return ToolSpec(
        name="fetch_url",
        description=(
            "Read the page or PDF at a URL. Long pages come in parts; "
            "the result gives the next offset, or use find to get only what you need. "
            "links=true lists the links on the page."
        ),
        when_to_use="the user gives a URL, or a search result needs reading in full.",
        when_not_to_use="there is no URL yet: web_search first.",
        examples=(
            ToolExample(
                "the previous result said the next part starts at 8000",
                {"url": "https://example.com/post", "offset": 8000},
            ),
        ),
        args_model=FetchUrlArgs,
        func=run,
        risk=Risk.READ_EXTERNAL,
        flag="tools.fetch_url",
        timeout_s=60,  # 大的 PDF 抽字要一些時間，和 read_attachment 相同
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    review = None
    if deps.moderator is not None:
        review = LinkReview(deps.moderator, deps.violations, deps.inputs, deps.pages)
    return make_fetch_url(deps.web, deps.pages, deps.site_order, review)
