"""檔案內容 → `InputFile`：看 magic bytes 辨識類型（不看副檔名），文字解碼、PDF 與
Word / Excel / PowerPoint 抽字（12 §2.2、§4）。"""

import io
import re
import zipfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import structlog

from shield_ai.inputs import mail, notebook
from shield_ai.inputs.hyperlinks import MAX_URL_CHARS
from shield_ai.safety.moderation.moderator import (
    IMAGE_BLOCKED,
    IMAGE_NOT_CONFIGURED,
    IMAGE_UNAVAILABLE,
)

if TYPE_CHECKING:
    from pypdf import PageObject

log = structlog.get_logger(__name__)

MAX_FILES = 5
"""每回合最多處理的附件數（12 §2.1）。"""
MAX_BYTES = 8 * 1024 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_TEXT_CHARS = 200_000
"""抽出的文字超過就截斷（12 §2.1）。"""
MAX_UNZIPPED = 100 * 1024 * 1024
"""Word / Excel / PowerPoint 解壓後的總大小上限：擋住壓縮炸彈。"""
MAX_XML = 10 * 1024 * 1024
"""每個整份載入記憶體的 XML 部分的大小上限（Word 本文、Excel 工作表逐段串流，不算）。
XML 壓縮率很高，8 MB 的檔案解壓後可能上百 MB，整份解析會撐爆主機記憶體（12 §4）。"""

TOO_MANY = f"每次最多處理 {MAX_FILES} 個附件，這個沒有處理"
TOO_BIG = f"檔案超過 {MAX_BYTES // 1024 // 1024} MB 的上限"
IMAGE_TOO_BIG = f"圖片超過 {MAX_IMAGE_BYTES // 1024 // 1024} MB 的上限"
_OVER = f"文字超過 {MAX_TEXT_CHARS:,} 字"
TRUNCATED = f"{_OVER}，只讀取前 {MAX_TEXT_CHARS:,} 字"
PDF_ENCRYPTED = "PDF 有密碼保護，讀不到內容"
PDF_BROKEN = "PDF 檔案損毀，讀不到內容"
PDF_PAGE_BROKEN = "（這一頁損毀，讀不到內容）"
PDF_NO_TEXT = "PDF 沒有文字層（可能是掃描檔），目前還不支援文字辨識（OCR）"
IMAGE_PENDING = "還沒經過圖片審查"
IMAGE_READY = "圖片不用 read_attachment 讀取"
"""通過圖片審查、這回合會交給模型看（或轉成文字描述）的圖片（#127）。"""
_BLOCKED_HINT = "。直接告訴使用者就好，重新上傳也一樣，不是檔案格式或傳輸的問題"
"""只寫給模型看（#691）：不然它會猜是檔案壞掉，請使用者再傳一次。"""
LISTING = "使用者這次附上的檔案（內容用 read_attachment 讀取）："
"""附件清單的第一行；前面是使用者自己寫的文字。"""
_WITHHELD = (IMAGE_NOT_CONFIGURED, IMAGE_UNAVAILABLE)
"""沒有審查到、所以沒交給模型的圖片：頁尾列為未處理，`image_edit` 也不能用（#691）。"""
OFFICE = "這種 Office 格式不支援，只讀得了 .docx、.xlsx、.pptx"
OFFICE_LEGACY = (
    "舊版 Office 格式（.doc、.xls、.ppt）或有密碼保護的 Office 檔案讀不到，"
    "請另存成 .docx、.xlsx、.pptx"
)
RTF = "RTF 文件讀不到內容，請另存成 .docx"
OTHER_DOCUMENT = (
    "OpenDocument（.odt、.ods、.odp）、Apple 文件與電子書讀不到，"
    "請另存成 .docx、.xlsx、.pptx 或 PDF"
)
OFFICE_BROKEN = "檔案損毀，讀不到內容"
OFFICE_TOO_BIG = "檔案內容太大（解壓後），主機上讀不了"
ARCHIVE = "壓縮檔與執行檔不支援，不會解壓或執行"
MEDIA = "音訊與影片檔暫不支援"
PHOTO = "HEIC、AVIF 圖片不支援，請轉成 JPG 或 PNG 再上傳"
UNKNOWN = "無法辨識的檔案格式"

Kind = Literal["text", "pdf", "image", "unsupported"]
CSV = "text/csv"

_IMAGES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
_ARCHIVES = (b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00")
_EXECUTABLES = (b"\x7fELF", b"MZ", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe")
_MEDIA = (b"ID3", b"OggS", b"fLaC", b"\x1a\x45\xdf\xa3")
_PHOTO_BRANDS = (
    b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1", b"avif", b"avis",
)  # fmt: skip
"""HEIC（iPhone 照片）、AVIF 和 MP4 用同一種容器，靠 `ftyp` 後面的代號分辨。"""
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
"""舊版 Office 與加密的 Office Open XML 都是 OLE 複合文件。"""


@dataclass(frozen=True, slots=True)
class InputFile:
    index: int
    """附件編號（從 1 開始），`read_attachment` 用它指定附件。"""
    name: str
    kind: Kind
    size: int
    """原始檔案的位元組數。"""
    media_type: str = ""
    """圖片的 MIME（之後交給 vision 模型時用，#127）；CSV 是 `text/csv`（先給前 20 列）。"""
    text: str = ""
    """抽出的文字；只有 `text` 類型有值。原始檔案不保存（12 §3.1）。"""
    note: str = ""
    """給模型與使用者看的說明：沒處理的原因、被截斷等。"""
    url: str = ""
    """圖片的 Discord 附件網址：`image_edit` 要用時才重新下載，原圖不留在記憶體（#125）。"""
    label: str = ""
    """文字類的類型名稱，例如「網頁」「Google 文件」「Word 文件」；空的 = 「文字」或「CSV」。"""
    pages: tuple[int, ...] = ()
    """PDF 每頁、每張投影片、每個工作表在 `text` 裡的開始位置，`read_attachment` 依頁讀取用。"""
    data: bytes = field(default=b"", repr=False)
    """圖片的原始內容：只在 `Inputs.prepare` 裡短暫存在，審查後交給這回合的模型（#127）。"""
    digest: str = ""
    """審查通過的圖片的 SHA-256：`image_edit` 重新下載後要是同一份（#691）；沒審查到的是空的。"""

    @property
    def linked(self) -> bool:
        """訊息裡的連結，名稱就是網址；Discord 的檔名不會有斜線。"""
        return self.name.lower().startswith(("http://", "https://"))

    def describe(self) -> str:
        """附件清單的一行，例如 `[附件 1] 報告.txt（文字，1,234 字，12 KB）`。"""
        name = " ".join(self.name.split())
        if self.kind == "text":
            label = self.label or ("CSV" if self.media_type == CSV else "文字")
            detail = f"{label}，{len(self.text):,} 字，{_size(self.size)}"
        elif self.kind == "image":
            detail = f"圖片，{_size(self.size)}"
        elif self.kind == "pdf":
            detail = f"PDF，{len(self.pages)} 頁，{len(self.text):,} 字，{_size(self.size)}"
        else:
            detail = "未處理"
        if self.note:
            detail += f"；{self.note}"
        if self.note == IMAGE_BLOCKED:
            detail += _BLOCKED_HINT
        return f"[附件 {self.index}] {name}（{detail}）"


def _size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    return f"{max(1, round(size / 1024))} KB"


MAX_DAMAGED = 0.02
"""UTF-8 文字最多容許多少比例的字解不開；再多就不是文字檔。"""
_COMMON = frozenset("的一是不了在有我他你和就也人大中上下到地出，。、：！？")
"""繁簡寫法一樣的常用字與標點：分辨 Big5 與 GBK 用。"""


_KANA = re.compile("[ぁ-んァ-ヶー]")
MIN_KANA = 0.1
"""日文的假名通常占三成以上；中文的 Big5、GBK 檔案用 Shift-JIS 解開時幾乎沒有全形假名。"""


def _japanese(data: bytes) -> str | None:
    """Shift-JIS（cp932）。日文檔案多半也能用 GBK 解開，只是變成亂碼，所以要先試。"""
    try:
        text = data.decode("cp932")
    except UnicodeDecodeError:
        return None
    kana = len(_KANA.findall(text))
    # 中文檔案誤用 Shift-JIS 解開時，大多變成半形假名
    if kana <= len(re.findall("[\uff61-\uff9f]", text)):
        return None
    return text if kana > sum(not c.isascii() for c in text) * MIN_KANA else None


_HIGH = re.compile(rb"[\x80-\xff]+")
_WESTERN = frozenset("€…‘’“”•–—™£©«®°»½ÀÇÈÉÖÜßàáâãäåæçèéêëìíîïñòóôõöøùúûü".encode("cp1252"))
"""西文檔案常見的標點與字母。"""
MAX_WESTERN = 0.25
"""西文檔案裡非 ASCII 位元組的比例上限；中文、日文檔案通常超過一半。"""


def _western(data: bytes) -> str | None:
    """Windows-1252：特殊字元單獨夾在英文字母之間，中文、日文的則大多兩個以上連在一起。

    GBK 也能解開大部分的英文檔案，只是 `It’s` 會變成 `It抯`，所以要先試（#527）。
    """
    runs = _HIGH.findall(data)
    high = b"".join(runs)
    if not high or not _WESTERN.issuperset(high) or len(high) > len(data) * MAX_WESTERN:
        return None
    single = sum(len(run) == 1 for run in runs)
    return data.decode("cp1252") if single >= len(runs) * 0.6 else None


def _legacy_chinese(data: bytes) -> str | None:
    """Big5（cp950）或簡體的 GBK。GBK 的檔案多半也能用 Big5 解開，只是變成亂碼，
    所以兩種都解得開時選常用字比較多的；一樣多時當成台灣常見的 Big5。"""
    found = []
    for encoding in ("cp950", "gbk"):
        try:
            found.append(data.decode(encoding))
        except UnicodeDecodeError:
            continue
    return max(found, key=lambda text: sum(c in _COMMON for c in text), default=None)


def decode_legacy(data: bytes) -> str | None:
    """沒有宣告編碼、也不是 UTF-8 的文字：Windows-1252、Shift-JIS、Big5 或 GBK；
    都不是就回傳 None。"""
    return _western(data) or _japanese(data) or _legacy_chinese(data)


def _decode(data: bytes) -> str | None:
    """UTF-8（可以有 BOM）、有 BOM 的 UTF-16，或 Shift-JIS、Big5、GBK；都不是就回傳 None。

    只壞了幾個字的 UTF-8（例如被切在中文字中間的日誌）照樣讀，壞掉的字變成 `�`。
    """
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            return None
    if b"\x00" in data[:8192]:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    if (text := decode_legacy(data)) is not None:
        return text
    text = data.decode("utf-8-sig", errors="replace")
    return text if text.count("\ufffd") <= len(text) * MAX_DAMAGED else None


def _unsupported(data: bytes) -> str:
    if data.startswith(b"PK\x03\x04"):
        return ARCHIVE
    if data.startswith(_OLE):
        return OFFICE_LEGACY
    if data.startswith(_ARCHIVES + _EXECUTABLES):
        return ARCHIVE
    if data[4:8] == b"ftyp" and data[8:12] in _PHOTO_BRANDS:
        return PHOTO
    is_riff_media = data.startswith(b"RIFF") and data[8:12] in (b"WAVE", b"AVI ")
    if data.startswith(_MEDIA) or data[4:8] == b"ftyp" or is_riff_media:
        return MEDIA
    return UNKNOWN


def _zip(index: int, name: str, data: bytes) -> InputFile | None:
    """docx / xlsx / pptx 也是 zip，用目錄裡的 `[Content_Types].xml` 分辨；不是文件就
    回傳 None（當成一般壓縮檔，不解壓）。抽出的投影片、工作表各標上編號，`pages` 記下開始位置。"""
    from shield_ai.inputs import office  # 延遲載入：只有收到 zip 才載入 XML 解析器（12 §4）

    size = len(data)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
    except zipfile.BadZipFile:
        return None
    names = {entry.filename for entry in entries}
    if "[Content_Types].xml" not in names:
        # OpenDocument 與 EPUB 規定要有 `mimetype`；Apple 的文件內容是 `.iwa`
        if "mimetype" in names or any(entry.endswith(".iwa") for entry in names):
            return InputFile(index, name, "unsupported", size, note=OTHER_DOCUMENT)
        return None
    fmt = office.format_of(names)
    if fmt is None:
        return InputFile(index, name, "unsupported", size, note=OFFICE)
    loaded = max(
        (
            entry.file_size
            for entry in entries
            if entry.filename.endswith((".xml", ".rels"))
            and not entry.filename.startswith(office.STREAMED)
        ),
        default=0,
    )
    if sum(entry.file_size for entry in entries) > MAX_UNZIPPED or loaded > MAX_XML:
        return InputFile(index, name, "unsupported", size, note=OFFICE_TOO_BIG)
    try:
        extracted = office.extract(fmt, data, MAX_TEXT_CHARS)
    except Exception:  # 壞掉的檔案會讓解析器丟出各種例外（zip、XML、缺少部分）
        return InputFile(index, name, "unsupported", size, note=OFFICE_BROKEN)
    unit = office.UNITS.get(fmt)
    starts: list[int] = []
    length = 0
    for chunk in extracted.chunks:
        starts.append(length)
        length += len(chunk)
    text = "".join(extracted.chunks)
    note = ""
    if len(text) > MAX_TEXT_CHARS or len(starts) < extracted.total:
        text, note = text[:MAX_TEXT_CHARS], TRUNCATED
        if unit:
            measure, noun = unit
            read = f"第 {len(starts)} {measure}{noun}（共 {extracted.total} {measure}）"
            note = f"{_OVER}，只讀取到{read}"
    label = office.LABELS[fmt]
    pages = tuple(starts) if unit else ()
    return InputFile(index, name, "text", size, text=text, note=note, label=label, pages=pages)


MAX_FIELD_DEPTH = 10
"""表單欄位往上找幾層；壞掉的 PDF 會互相指成一圈。"""
_PASSWORD = 1 << 13
"""表單欄位旗標的「密碼」（ISO 32000-1 表 228）。"""


def _field_value(field: Any, *keys: str) -> Any:
    """表單欄位的設定；自己沒有寫的，用上層欄位的。`get` 不會讀出間接參照的內容，要用 `[]`。"""
    for _ in range(MAX_FIELD_DEPTH):
        for key in keys:
            if key in field:
                return field[key]
        if "/Parent" not in field:
            break
        field = field["/Parent"]
    return None


def _form_fields(page: "PageObject") -> str:
    """這一頁填好的表單欄位，一行一個；填的內容不在頁面的文字層裡（#489）。"""
    lines = []
    annotations = _field_value(page, "/Annots")
    for reference in annotations if isinstance(annotations, list) else ():
        widget = reference.get_object()
        if widget.get("/Subtype") != "/Widget":
            continue
        kind, value = _field_value(widget, "/FT"), _field_value(widget, "/V")
        if kind == "/Btn" and value is not None:
            text = "☐" if widget.get("/AS", value) == "/Off" else "☑"
        elif kind in ("/Tx", "/Ch") and not (_field_value(widget, "/Ff") or 0) & _PASSWORD:
            text = "、".join(value) if isinstance(value, list) else str(value or "")
        else:
            continue
        if text.strip():
            name = " ".join(str(_field_value(widget, "/TU", "/T") or "").split())
            lines.append(f"{name}：{text.strip()}")
    return "\n".join(["〔表單欄位〕", *lines]) if lines else ""


MAX_PAGE_LINKS = 20


def _page_links(page: "PageObject", text: str) -> str:
    """這一頁的超連結，一行一個；PDF 沒有記錄是哪幾個字，內文已經寫出來的不列（#537）。"""
    written = "".join(text.split())
    links: list[str] = []
    annotations = _field_value(page, "/Annots")
    for reference in annotations if isinstance(annotations, list) else ():
        annotation = reference.get_object()
        if annotation.get("/Subtype") != "/Link" or "/A" not in annotation:
            continue
        url = str(annotation["/A"].get("/URI", "")).strip()
        bare = url.partition("://")[2].rstrip("/")
        if not url.startswith(("http://", "https://")) or len(url) > MAX_URL_CHARS:
            continue
        if url not in links and bare not in written:
            links.append(url)
    return "\n".join(["〔這一頁的連結〕", *links[:MAX_PAGE_LINKS]]) if links else ""


def _pdf(index: int, name: str, data: bytes) -> InputFile:
    """逐頁抽字，每頁前面標上頁碼；累積超過 `MAX_TEXT_CHARS` 就停在那一頁。"""
    from pypdf import PdfReader  # 延遲載入：只有收到 PDF 才占記憶體（12 §4）

    size = len(data)
    try:
        reader = PdfReader(io.BytesIO(data))
        # 只設了「擁有者密碼」（限制列印、複製）的 PDF 用空密碼就能開
        if reader.is_encrypted and not reader.decrypt(""):
            return InputFile(index, name, "unsupported", size, note=PDF_ENCRYPTED)
        total = len(reader.pages)
        chunks: list[str] = []
        starts: list[int] = []
        broken: list[int] = []
        length, found = 0, False
        for number, page in enumerate(reader.pages, 1):
            if length >= MAX_TEXT_CHARS:
                break
            try:
                page_text = page.extract_text().strip()
            except Exception:  # 一頁壞掉不影響其他頁
                page_text, broken = PDF_PAGE_BROKEN, [*broken, number]
            else:
                try:
                    page_text = f"{page_text}\n{_form_fields(page)}".strip()
                except Exception:  # 表單壞掉不影響頁面上的文字
                    log.warning("pdf_form_failed")
                found = found or bool(page_text)
                try:
                    page_text = f"{page_text}\n{_page_links(page, page_text)}".strip()
                except Exception:  # 連結壞掉不影響頁面上的文字
                    log.warning("pdf_links_failed")
            starts.append(length)
            chunks.append(f"〔第 {number} 頁〕\n{page_text}\n\n")
            length += len(chunks[-1])
    except Exception:  # 壞掉的 PDF 會讓 pypdf 丟出各種例外，不只 PyPdfError
        return InputFile(index, name, "unsupported", size, note=PDF_BROKEN)
    if not found:
        note = PDF_BROKEN if broken else PDF_NO_TEXT
        return InputFile(index, name, "unsupported", size, note=note)
    text = "".join(chunks)
    note = f"第 {'、'.join(map(str, broken))} 頁損毀，讀不到內容" if broken else ""
    if len(starts) < total or len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
        note = f"{_OVER}，只讀取到第 {len(starts)} 頁（共 {total} 頁）"
    return InputFile(index, name, "pdf", size, text=text, note=note, pages=tuple(starts))


def to_input_file(index: int, name: str, data: bytes) -> InputFile:
    """依內容辨識類型；文字直接解碼、PDF 與 Office 檔案抽字，超過 `MAX_TEXT_CHARS` 截斷。

    抽字會花幾秒 CPU，呼叫端要用 `asyncio.to_thread` 執行，不要卡住事件迴圈。
    """
    size = len(data)
    # 有些系統產生的 PDF 前面多了 BOM 或換行，一般閱讀器照樣打得開
    if data[:1024].lstrip(b"\xef\xbb\xbf\x00\t\r\n ").startswith(b"%PDF-"):
        return _pdf(index, name, data)
    if data.startswith(b"PK\x03\x04") and (file := _zip(index, name, data)) is not None:
        return file
    media_type = next((t for magic, t in _IMAGES if data.startswith(magic)), "")
    if not media_type and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        media_type = "image/webp"
    if media_type:
        if size > MAX_IMAGE_BYTES:
            return InputFile(index, name, "unsupported", size, note=IMAGE_TOO_BIG)
        return InputFile(
            index, name, "image", size, media_type=media_type, note=IMAGE_PENDING, data=data
        )
    if data.startswith(b"{\\rtf"):
        # 整份是 ASCII，會被當成文字；但中文都寫成代碼，讀到的不是內容
        return InputFile(index, name, "unsupported", size, note=RTF)
    note = label = ""
    if (text := mail.extract(data, _decode)) is not None:
        label = "電子郵件"
    elif (text := _decode(data)) is None:
        return InputFile(index, name, "unsupported", size, note=_unsupported(data))
    elif (cells := notebook.extract(text)) is not None:
        text, label = cells, "Jupyter 筆記本"
    if len(text) > MAX_TEXT_CHARS:
        text, note = text[:MAX_TEXT_CHARS], TRUNCATED
    # 副檔名只決定 read_attachment 怎麼分段，不決定類型（類型已經看過內容）
    media_type = CSV if name.lower().endswith(".csv") else ""
    return InputFile(
        index, name, "text", size, media_type=media_type, text=text, note=note, label=label
    )


def unprocessed(files: tuple[InputFile, ...], *, max_lines: int = 3) -> tuple[str, ...]:
    """回答卡頁尾的「未處理」（12 §2.1、§3）：讀不到內容的附件，同樣原因的併成一行；
    文字太長被截斷的也列出讀到哪裡。"""
    groups: dict[str, list[int]] = {}
    for file in files:
        if file.kind == "unsupported" or file.note in _WITHHELD:
            groups.setdefault(file.note, []).append(file.index)
    lines = [
        f"附件 {'、'.join(map(str, indexes))} 未處理：{note}" for note, indexes in groups.items()
    ]
    lines += [f"附件 {f.index} 只讀了一部分：{f.note}" for f in files if _OVER in f.note]
    if len(lines) > max_lines:
        lines[max_lines - 1 :] = [f"還有 {len(lines) - max_lines + 1} 種原因的附件未處理"]
    return tuple(lines)


def listing(files: tuple[InputFile, ...]) -> str:
    """交給 Agent 的附件清單（12 §2）：只列出檔案，內容要用 `read_attachment` 讀。"""
    lines = "\n".join(f.describe() for f in files)
    return f"{LISTING}\n{lines}"
