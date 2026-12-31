"""Markdown 轉成 Word 檔（#698，docs/12-attachments-and-media.md §4）。

模型只寫 Markdown，Word 由這裡的固定程式產生。只用標準函式庫：`python-docx` 會帶進 `lxml`，
超過主機的磁碟預算（#282）。連結只接受 http / https，沒有巨集、外部圖片與範本。

框線直接寫在每個表格上，每個編號清單有自己的編號定義：只寫在樣式裡或用 `startOverride`
重新編號時，有些軟體不會照做。
"""

import io
import re
import zipfile
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape, quoteattr

MAX_LEVEL = 5
"""清單最多縮排幾層（從 0 算），更深的都算這一層。"""
PAGE_WIDTH = 9026
"""A4 扣掉左右邊界的寬度（1/20 點）。"""

_INVALID = re.compile(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
"""XML 1.0 不允許的字元，留著 Word 會打不開。"""
_URL = r"https?://(?:[^\s()<>]|\([^\s()<>]*\)){1,2000}"
# 長度都有上限：沒有配對的符號很多時，才不會每個都往後找到底
_INLINE = re.compile(
    r"\\(?P<escaped>[\\`*_{}\[\]()#+\-.!|~<>])"
    r"|`(?P<code>[^`]{1,1000})`"
    r"|\*\*\*(?P<both>(?!\s).{1,1000}?)\*\*\*"
    r"|\*\*(?P<bold>(?!\s).{1,1000}?)\*\*"
    r"|(?<!\w)__(?P<bold2>(?!\s).{1,1000}?)__(?!\w)"
    r"|\*(?P<italic>(?![\s*]).{1,1000}?)(?<!\s)\*"
    r"|(?<!\w)_(?P<italic2>(?![\s_]).{1,1000}?)(?<!\s)_(?!\w)"
    r"|~~(?P<strike>(?!\s).{1,1000}?)~~"
    rf"|\[(?P<label>[^\[\]]{{1,500}})\]\(<?(?P<target>{_URL})>?\)"
    r"|(?P<url>https?://[^\s()<>\"'（）「」『』【】，。、；：！？|]{1,2000})"
    r"|(?P<br><br\s*/?>)",
    re.IGNORECASE,
)
_MARKS = {
    "both": {"b", "i"},
    "bold": {"b"},
    "bold2": {"b"},
    "italic": {"i"},
    "italic2": {"i"},
    "strike": {"strike"},
}
_PROPERTIES = {
    "link": '<w:rStyle w:val="Hyperlink"/>',
    "code": '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/>',
    "b": "<w:b/>",
    "i": "<w:i/>",
    "strike": "<w:strike/>",
}
"""照 Word 規定的先後順序排列。"""

_FENCE = re.compile(r"\s*(`{3,}|~{3,})")
_HEADING = re.compile(r"\s{0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$")
_ITEM = re.compile(r"(\s*)(?:[-*+]|(\d{1,9})[.)])\s+(.*)")
_RULE = re.compile(r"\s*([-*_])(?:\s*\1){2,}\s*$")
_DIVIDER = re.compile(r"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
_CELL = re.compile(r"(?<!\\)\|")


def to_docx(markdown: str) -> bytes:
    """轉成 .docx 的內容。認不得的語法照原樣當成文字，不會失敗。"""
    return _Writer().write(_INVALID.sub("", markdown))


def _link_target(url: str) -> str | None:
    """寫得進檔案的網址；格式錯誤的網址會讓 Word 說整個檔案損毀，所以只留文字。"""
    try:
        parts = urlsplit(url)
        if not parts.hostname or parts.port == 0:
            return None
    except ValueError:
        return None
    return re.sub(r'[<>"{}|\\^`]', lambda found: quote(found[0]), url)


def _run(text: str, marks: frozenset[str]) -> str:
    properties = "".join(xml for mark, xml in _PROPERTIES.items() if mark in marks)
    return f'<w:r><w:rPr>{properties}</w:rPr><w:t xml:space="preserve">{escape(text)}</w:t></w:r>'


def _paragraph(body: str, style: str = "", properties: str = "") -> str:
    styled = f'<w:pStyle w:val="{style}"/>' if style else ""
    return f"<w:p><w:pPr>{styled}{properties}</w:pPr>{body}</w:p>"


def _cells(line: str) -> list[str]:
    row = line.strip().removeprefix("|")
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip() for cell in _CELL.split(row)]


@dataclass(slots=True)
class _Writer:
    links: list[str] = field(default_factory=list)
    numbers: list[tuple[int, int]] = field(default_factory=list)
    """編號清單：（層, 從幾開始）。"""
    indents: list[int] = field(default_factory=list)
    """目前清單每一層的縮排。"""
    counting: dict[int, int] = field(default_factory=dict)
    """每一層正在用的編號清單。"""

    def write(self, markdown: str) -> bytes:
        body = "".join(self._blocks(markdown.expandtabs(4).splitlines()))
        parts = {
            "[Content_Types].xml": _CONTENT_TYPES,
            "_rels/.rels": _ROOT_RELATIONS,
            "word/document.xml": f"<w:document {_NAMESPACES}><w:body>{body}{_PAGE}</w:body>"
            "</w:document>",
            "word/_rels/document.xml.rels": self._relations(),
            "word/styles.xml": _STYLES,
            "word/numbering.xml": self._numbering(),
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as file:
            for name, xml in parts.items():
                file.writestr(name, f'<?xml version="1.0" encoding="UTF-8"?>\n{xml}')
        return buffer.getvalue()

    def _blocks(self, lines: list[str]) -> list[str]:
        blocks: list[str] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            index += 1
            if not line.strip():
                continue
            if not line.startswith(" ") and not _ITEM.match(line):
                self.indents, self.counting = [], {}
            if fence := _FENCE.match(line):
                while index < len(lines) and not lines[index].strip().startswith(fence[1]):
                    blocks.append(_paragraph(_run(lines[index], frozenset()), "Code"))
                    index += 1
                index += 1
            elif heading := _HEADING.match(line):
                blocks.append(
                    _paragraph(self._inline(heading[2]), f"Heading{min(len(heading[1]), 4)}")
                )
            elif _RULE.match(line):
                blocks.append(_paragraph("", properties=_LINE))
            elif "|" in line and index < len(lines) and self._is_table(line, lines[index]):
                end = index + 1
                while end < len(lines) and "|" in lines[end]:
                    end += 1
                blocks.append(self._table([_cells(row) for row in (line, *lines[index + 1 : end])]))
                index = end
            elif item := _ITEM.match(line):
                blocks.append(self._item(len(item[1]), item[2], item[3]))
            elif line.lstrip().startswith(">"):
                blocks.append(_paragraph(self._inline(line.lstrip(" >")), "Quote"))
            else:
                blocks.append(_paragraph(self._inline(line.strip())))
        return blocks

    @staticmethod
    def _is_table(head: str, divider: str) -> bool:
        return bool(_DIVIDER.match(divider)) and len(_cells(head)) == len(_cells(divider))

    def _item(self, indent: int, number: str | None, text: str) -> str:
        while self.indents and indent < self.indents[-1]:
            self.indents.pop()
        if not self.indents or indent > self.indents[-1]:
            self.indents.append(indent)
        level = min(len(self.indents) - 1, MAX_LEVEL)
        keep = level if number else level - 1
        self.counting = {at: used for at, used in self.counting.items() if at <= keep}
        if number is None:
            used = level + 1
        elif level in self.counting:
            used = self.counting[level]
        else:
            self.numbers.append((level, int(number)))
            used = self.counting[level] = MAX_LEVEL + 1 + len(self.numbers)
        numbering = f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{used}"/></w:numPr>'
        return _paragraph(self._inline(text), "ListParagraph", numbering)

    def _table(self, rows: list[list[str]]) -> str:
        columns = len(rows[0])
        width = PAGE_WIDTH // columns
        grid = f'<w:gridCol w:w="{width}"/>' * columns
        body = "".join(
            f"<w:tr>{'<w:trPr><w:tblHeader/></w:trPr>' if at == 0 else ''}"
            + "".join(
                f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/></w:tcPr>'
                f"{_paragraph(self._inline(cell, frozenset({'b'} if at == 0 else ())))}</w:tc>"
                for cell in (row + [""] * columns)[:columns]
            )
            + "</w:tr>"
            for at, row in enumerate(rows)
        )
        # 後面空一段：兩個表格相鄰時 Word 會接成一個
        return f"<w:tbl>{_TABLE}<w:tblGrid>{grid}</w:tblGrid>{body}</w:tbl>{_paragraph('')}"

    def _inline(self, text: str, marks: frozenset[str] = frozenset()) -> str:
        runs: list[str] = []
        start = 0
        for found in _INLINE.finditer(text):
            if before := text[start : found.start()]:
                runs.append(_run(before, marks))
            start = found.end()
            kind = found.lastgroup or ""
            if kind == "escaped":
                runs.append(_run(found["escaped"], marks))
            elif kind == "code":
                runs.append(_run(found["code"], marks | {"code"}))
            elif kind == "br":
                runs.append("<w:r><w:br/></w:r>")
            elif kind in ("target", "url"):
                runs.append(self._link(found, marks))
            else:
                runs.append(self._inline(found[kind], marks | _MARKS[kind]))
        if rest := text[start:]:
            runs.append(_run(rest, marks))
        return "".join(runs)

    def _link(self, found: re.Match[str], marks: frozenset[str]) -> str:
        url = found["target"] or found["url"]
        target = _link_target(url)
        if target is None:
            return _run(found[0], marks)
        self.links.append(target)
        shown = _run(found["label"] or url, marks | {"link"})
        return f'<w:hyperlink r:id="link{len(self.links)}">{shown}</w:hyperlink>'

    def _relations(self) -> str:
        links = "".join(
            f'<Relationship Id="link{at}" Type="{_OFFICE}/hyperlink" Target={quoteattr(url)} '
            'TargetMode="External"/>'
            for at, url in enumerate(self.links, 1)
        )
        return (
            f'<Relationships xmlns="{_PACKAGE}/relationships">'
            f'<Relationship Id="styles" Type="{_OFFICE}/styles" Target="styles.xml"/>'
            f'<Relationship Id="numbering" Type="{_OFFICE}/numbering" Target="numbering.xml"/>'
            f"{links}</Relationships>"
        )

    def _numbering(self) -> str:
        """前面固定是每一層的項目符號，後面是每個編號清單各一個。"""
        bullets = [(level, 1, "bullet", "•") for level in range(MAX_LEVEL + 1)]
        numbers = [(level, start, "decimal", f"%{level + 1}.") for level, start in self.numbers]
        lists = list(enumerate(bullets + numbers, 1))
        shapes = "".join(
            f'<w:abstractNum w:abstractNumId="{at}"><w:lvl w:ilvl="{level}">'
            f'<w:start w:val="{start}"/><w:numFmt w:val="{form}"/><w:lvlText w:val="{text}"/>'
            f'<w:lvlJc w:val="left"/><w:pPr><w:ind w:left="{480 * (level + 1)}" '
            'w:hanging="360"/></w:pPr></w:lvl></w:abstractNum>'
            for at, (level, start, form, text) in lists
        )
        used = "".join(
            f'<w:num w:numId="{at}"><w:abstractNumId w:val="{at}"/></w:num>' for at, _ in lists
        )
        return f"<w:numbering {_NAMESPACES}>{shapes}{used}</w:numbering>"


_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006"
_NAMESPACES = (
    f'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="{_OFFICE}"'
)
_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml"
_CONTENT_TYPES = (
    f'<Types xmlns="{_PACKAGE}/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    f'<Override PartName="/word/document.xml" ContentType="{_TYPE}.document.main+xml"/>'
    f'<Override PartName="/word/styles.xml" ContentType="{_TYPE}.styles+xml"/>'
    f'<Override PartName="/word/numbering.xml" ContentType="{_TYPE}.numbering+xml"/>'
    "</Types>"
)
_ROOT_RELATIONS = (
    f'<Relationships xmlns="{_PACKAGE}/relationships"><Relationship Id="document" '
    f'Type="{_OFFICE}/officeDocument" Target="word/document.xml"/></Relationships>'
)
_PAGE = (
    '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1440" '
    'w:bottom="1440" w:left="1440" w:header="720" w:footer="720" w:gutter="0"/></w:sectPr>'
)
_LINE = '<w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="999999"/></w:pBdr>'
_BORDERS = "".join(
    f'<w:{side} w:val="single" w:sz="4" w:space="0" w:color="808080"/>'
    for side in ("top", "left", "bottom", "right", "insideH", "insideV")
)
_TABLE = (
    f'<w:tblPr><w:tblW w:w="{PAGE_WIDTH}" w:type="dxa"/><w:tblBorders>{_BORDERS}</w:tblBorders>'
    '<w:tblCellMar><w:left w:w="100" w:type="dxa"/><w:right w:w="100" w:type="dxa"/>'
    "</w:tblCellMar></w:tblPr>"
)


def _style(key: str, name: str, paragraph: str = "", text: str = "") -> str:
    return (
        f'<w:style w:type="paragraph" w:styleId="{key}"><w:name w:val="{name}"/>'
        f'<w:basedOn w:val="Normal"/><w:pPr>{paragraph}</w:pPr><w:rPr>{text}</w:rPr></w:style>'
    )


_STYLES = (
    f"<w:styles {_NAMESPACES}><w:docDefaults><w:rPrDefault><w:rPr>"
    '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Microsoft JhengHei"/>'
    '<w:sz w:val="24"/><w:lang w:val="en-US" w:eastAsia="zh-TW"/></w:rPr></w:rPrDefault>'
    '<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="300" w:lineRule="auto"/></w:pPr>'
    "</w:pPrDefault></w:docDefaults>"
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
    "</w:style>"
    + "".join(
        _style(
            f"Heading{level}",
            f"heading {level}",
            f'<w:keepNext/><w:spacing w:before="240"/><w:outlineLvl w:val="{level - 1}"/>',
            f'<w:b/><w:sz w:val="{size}"/>',
        )
        for level, size in ((1, 36), (2, 30), (3, 26), (4, 24))
    )
    + _style("ListParagraph", "List Paragraph")
    + _style("Quote", "Quote", '<w:ind w:left="480"/>', '<w:color w:val="555555"/>')
    + _style(
        "Code",
        "Code",
        '<w:shd w:val="clear" w:color="auto" w:fill="F2F2F2"/><w:spacing w:after="0"/>',
        '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/><w:sz w:val="20"/>',
    )
    + '<w:style w:type="character" w:styleId="Hyperlink"><w:name w:val="Hyperlink"/>'
    '<w:rPr><w:color w:val="0563C1"/><w:u w:val="single"/></w:rPr></w:style></w:styles>'
)
