"""電子郵件（.eml）→ 文字：寄件者、日期、主旨與內文；附件只列出檔名。

.eml 整份是 ASCII，中文的主旨與內文都寫成 base64 或 quoted-printable，當成文字讀到的
只是代碼（#522）。
"""

import re
from collections.abc import Callable
from email import message_from_bytes, policy
from email.message import MIMEPart

_FIRST_LINE = re.compile(rb"(?:From |[A-Za-z][A-Za-z0-9-]*:)")
_MIME = re.compile(rb"^MIME-Version:", re.IGNORECASE | re.MULTILINE)
_BLANK_LINE = re.compile(rb"\r?\n\r?\n")
_HEAD = 64 * 1024
"""只在開頭找郵件標頭。"""
_HEADERS = {"From": "寄件者", "To": "收件者", "Cc": "副本", "Date": "日期", "Subject": "主旨"}
_CHARSETS = {"big5": "cp950", "gb2312": "gb18030", "gbk": "gb18030"}
"""宣告的編碼用擴充的版本解讀：Python 的 `big5` 沒有「碁」，`gb2312` 沒有「镕」。"""


def extract(data: bytes, decode: Callable[[bytes], str | None]) -> str | None:
    """不是郵件時回傳 `None`，由呼叫端照一般文字處理。`decode` 用來解讀沒有宣告編碼的內文。"""
    head = _BLANK_LINE.split(data[:_HEAD].lstrip(), maxsplit=1)[0]
    if not _FIRST_LINE.match(head) or not _MIME.search(head):
        return None
    try:
        return _extract(data, decode)
    except Exception:  # 壞掉的標頭會讓 `email` 丟出各種例外；照一般文字讀
        return None


def _extract(data: bytes, decode: Callable[[bytes], str | None]) -> str | None:
    message = message_from_bytes(data, policy=policy.default)
    if "From" not in message:
        return None
    lines = [f"{label}：{message[name]}" for name, label in _HEADERS.items() if message[name]]
    body = message.get_body(("plain", "html"))
    if body is not None:
        lines += ["", "\n".join(_text(body, decode).strip().splitlines())]
    attachments = [part.get_filename() or "（沒有檔名）" for part in message.iter_attachments()]
    if attachments:
        lines += ["", f"〔郵件附件，沒有讀取〕{'、'.join(attachments)}"]
    elif body is None:
        return None  # 結構壞掉、找不到內文
    return "\n".join(lines)


def _text(part: MIMEPart, decode: Callable[[bytes], str | None]) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    if charset := part.get_content_charset():
        try:
            return payload.decode(_CHARSETS.get(charset, charset), errors="replace")
        except LookupError:
            pass
    return decode(payload) or payload.decode("utf-8", errors="replace")
