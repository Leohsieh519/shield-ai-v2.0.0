"""超連結的文字看不出目的地時（「報名請按這裡」），在後面補上網址（#533、#535）。"""

import re

_VAGUE = re.compile(
    r"這裡|這裏|這邊|此處|點此|按此|點我|連結|網址|下載|報名|申請|表單|附件"
    r"|\b(?:here|link|download|form|apply|register)\b",
    re.IGNORECASE,
)
MAX_VAGUE_CHARS = 12
_FILE = re.compile(r"\.(?:pdf|docx?|xlsx?|pptx?|od[tsp]|csv|zip)(?:[?#]|$)", re.IGNORECASE)
MAX_LINKS = 100
"""一個網頁或一份檔案最多補幾個。"""
MAX_URL_CHARS = 500


class LinkTargets:
    """決定哪些連結要補上網址；一個網頁或一份檔案用一個。"""

    def __init__(self) -> None:
        self._left = MAX_LINKS

    def suffix(self, text: str, url: str) -> str:
        """接在連結文字後面的 `（網址）`；看得出目的地的（選單、內文引用）回傳空字串。"""
        text = " ".join(text.split())
        if not url.startswith(("http://", "https://")) or not text or url in text:
            return ""
        vague = len(text) <= MAX_VAGUE_CHARS and _VAGUE.search(text)
        if not (vague or _FILE.search(url)) or len(url) > MAX_URL_CHARS or not self._left:
            return ""
        self._left -= 1
        return f"（{url}）"
