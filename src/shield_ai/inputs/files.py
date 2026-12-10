"""檔案內容 → `InputFile`：看 magic bytes 辨識類型（不看副檔名），文字直接解碼（12 §2.2）。"""

import io
import zipfile
from dataclasses import dataclass
from typing import Literal

MAX_FILES = 5
"""每回合最多處理的附件數（12 §2.1）。"""
MAX_BYTES = 8 * 1024 * 1024
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_TEXT_CHARS = 200_000
"""抽出的文字超過就截斷（12 §2.1）。"""

TOO_MANY = f"每次最多處理 {MAX_FILES} 個附件，這個沒有處理"
TOO_BIG = f"檔案超過 {MAX_BYTES // 1024 // 1024} MB 的上限"
IMAGE_TOO_BIG = f"圖片超過 {MAX_IMAGE_BYTES // 1024 // 1024} MB 的上限"
TRUNCATED = f"文字超過 {MAX_TEXT_CHARS:,} 字，只讀取前 {MAX_TEXT_CHARS:,} 字"
PDF_PENDING = "PDF 抽字還沒有開放，目前讀不到內容"
IMAGE_PENDING = "目前還不能把圖片交給模型看"
OFFICE = "Word / Excel / PowerPoint 檔案之後才支援"
ARCHIVE = "壓縮檔與執行檔不支援，不會解壓或執行"
MEDIA = "音訊與影片檔暫不支援"
UNKNOWN = "無法辨識的檔案格式"

Kind = Literal["text", "pdf", "image", "unsupported"]

_IMAGES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)
_ARCHIVES = (b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00")
_EXECUTABLES = (b"\x7fELF", b"MZ", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe")
_MEDIA = (b"ID3", b"OggS", b"fLaC", b"\x1a\x45\xdf\xa3")


@dataclass(frozen=True, slots=True)
class InputFile:
    index: int
    """附件編號（從 1 開始），`read_attachment` 用它指定附件。"""
    name: str
    kind: Kind
    size: int
    """原始檔案的位元組數。"""
    media_type: str = ""
    """圖片的 MIME（之後交給 vision 模型時用，#127）。"""
    text: str = ""
    """抽出的文字；只有 `text` 類型有值。原始檔案不保存（12 §3.1）。"""
    note: str = ""
    """給模型與使用者看的說明：沒處理的原因、被截斷等。"""
    url: str = ""
    """圖片的 Discord 附件網址：`image_edit` 要用時才重新下載，原圖不留在記憶體（#125）。"""

    def describe(self) -> str:
        """附件清單的一行，例如 `[附件 1] 報告.txt（文字，1,234 字，12 KB）`。"""
        name = " ".join(self.name.split())
        if self.kind == "text":
            detail = f"文字，{len(self.text):,} 字，{_size(self.size)}"
        elif self.kind == "image":
            detail = f"圖片，{_size(self.size)}"
        elif self.kind == "pdf":
            detail = f"PDF，{_size(self.size)}"
        else:
            detail = "未處理"
        if self.note:
            detail += f"；{self.note}"
        return f"[附件 {self.index}] {name}（{detail}）"


def _size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    return f"{max(1, round(size / 1024))} KB"


def _decode(data: bytes) -> str | None:
    """UTF-8（可以有 BOM）、有 BOM 的 UTF-16，或台灣常見的 Big5（cp950）；都不是就回傳 None。"""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            return None
    if b"\x00" in data[:8192]:
        return None
    for encoding in ("utf-8-sig", "cp950"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _is_office(data: bytes) -> bool:
    """docx / xlsx / pptx 也是 zip，用目錄裡的 `[Content_Types].xml` 分辨（只讀目錄，不解壓）。"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return "[Content_Types].xml" in archive.namelist()
    except zipfile.BadZipFile:
        return False


def _unsupported(data: bytes) -> str:
    if data.startswith(b"PK\x03\x04"):
        return OFFICE if _is_office(data) else ARCHIVE
    if data.startswith(_ARCHIVES + _EXECUTABLES):
        return ARCHIVE
    is_riff_media = data.startswith(b"RIFF") and data[8:12] in (b"WAVE", b"AVI ")
    if data.startswith(_MEDIA) or data[4:8] == b"ftyp" or is_riff_media:
        return MEDIA
    return UNKNOWN


def to_input_file(index: int, name: str, data: bytes) -> InputFile:
    """依內容辨識類型；文字直接解碼，超過 `MAX_TEXT_CHARS` 截斷。"""
    size = len(data)
    if data.startswith(b"%PDF-"):
        return InputFile(index, name, "pdf", size, note=PDF_PENDING)
    media_type = next((t for magic, t in _IMAGES if data.startswith(magic)), "")
    if not media_type and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        media_type = "image/webp"
    if media_type:
        if size > MAX_IMAGE_BYTES:
            return InputFile(index, name, "unsupported", size, note=IMAGE_TOO_BIG)
        return InputFile(index, name, "image", size, media_type=media_type, note=IMAGE_PENDING)
    text = _decode(data)
    if text is None:
        return InputFile(index, name, "unsupported", size, note=_unsupported(data))
    note = ""
    if len(text) > MAX_TEXT_CHARS:
        text, note = text[:MAX_TEXT_CHARS], TRUNCATED
    return InputFile(index, name, "text", size, text=text, note=note)


def listing(files: tuple[InputFile, ...]) -> str:
    """交給 Agent 的附件清單（12 §2）：只列出檔案，內容要用 `read_attachment` 讀。"""
    lines = "\n".join(f.describe() for f in files)
    return f"使用者這次附上的檔案（內容用 read_attachment 讀取）：\n{lines}"
