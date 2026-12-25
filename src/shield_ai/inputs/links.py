"""訊息裡的連結 → `InputFile`（12 §2、§2.2）。

- 連結和附件一樣算進每回合 5 個的上限，收到訊息時就抓，Agent 看到的是附件清單。
- 一律經過 netguard（擋內網、大小上限、逾時）；網頁和 `fetch_url` 一樣抽出正文，
  其他內容照檔頭判斷類型（`to_input_file`）。
- 日誌不記網址（使用者輸入的內容）。
"""

import asyncio
import dataclasses
import re

import aiohttp
import structlog

from shield_ai.inputs.files import (
    CSV,
    MAX_BYTES,
    MAX_TEXT_CHARS,
    TRUNCATED,
    InputFile,
    to_input_file,
)
from shield_ai.safety import netguard
from shield_ai.tools.builtin.fetch_url import read_page

log = structlog.get_logger(__name__)

FETCH_FAILED = "連結讀取失敗"

_CJK_PUNCTUATION = "。，、；：！？「」『』（）【】《》〈〉…—～"
# 中文句子裡網址後面常直接接全形標點（「看 https://a.tw/x，謝謝」），全形標點不算網址的一部分
# Discord 的粗體、防雷、刪除線（`**網址**`、`||網址||`、`~~網址~~`）也不算（#431）
_CHAR = rf"(?:(?!\*\*|\|\||~~)[^\s<>()\[\]{{}}\"'`{_CJK_PUNCTUATION}])"
# 成對的括號是網址的一部分（維基百科的 `Mercury_(planet)`）；括號裡有中文時要接在 `_` 後面才算，
# 不然是句子裡的說明（「https://a.tw/x(很重要)」）
_URL = re.compile(
    rf"https?://(?:{_CHAR}|(?<=_)\({_CHAR}*\)|\((?:(?=[!-~]){_CHAR})*\))+", re.IGNORECASE
)
"""不分大小寫：手機鍵盤會把句首的網址變成 `Https://`（#483）。"""
_TRAILING = ".,;:!?*"
_HTML_TYPES = ("text/html", "application/xhtml+xml")


def find_links(text: str) -> list[str]:
    """訊息裡的 http / https 網址，依出現順序、去掉重複與句尾標點。"""
    links: list[str] = []
    for match in _URL.finditer(text):
        # `__網址__`、`_網址_`：前面也有底線時，後面的底線是格式，不是網址
        underlined = text[: match.start()].endswith("_")
        url = match[0].rstrip(_TRAILING + "_" if underlined else _TRAILING)
        if url not in links:
            links.append(url)
    return links


def _page(index: int, url: str, page: netguard.FetchResult) -> InputFile:
    title, text, *_ = read_page(page.body, page.url)
    if title:
        text = f"# {title}\n\n{text}"
    note = ""
    if len(text) > MAX_TEXT_CHARS:
        text, note = text[:MAX_TEXT_CHARS], TRUNCATED
    return InputFile(index, url, "text", len(page.body), text=text, note=note, label="網頁")


async def load_link(session: aiohttp.ClientSession, index: int, url: str) -> InputFile:
    """`session` 必須來自 `netguard.create_session()`。"""
    try:
        result = await netguard.fetch(session, url, max_bytes=MAX_BYTES)
    except netguard.NetguardError as exc:
        return InputFile(index, url, "unsupported", 0, note=f"{FETCH_FAILED}：{exc}")
    except (aiohttp.ClientError, ValueError) as exc:
        log.warning("link_fetch_failed", index=index, error=type(exc).__name__)
        return InputFile(index, url, "unsupported", 0, note=FETCH_FAILED)
    if result.status >= 400:
        note = f"{FETCH_FAILED}（網站回應 HTTP {result.status}）"
        return InputFile(index, url, "unsupported", 0, note=note)
    if result.content_type in _HTML_TYPES:
        return await asyncio.to_thread(_page, index, url, result)
    file = await asyncio.to_thread(to_input_file, index, url, result.body)
    if file.kind == "image":
        # image_edit 要用時才重新下載（#125）
        return dataclasses.replace(file, url=url)
    if file.kind == "text" and result.content_type == CSV:
        return dataclasses.replace(file, media_type=CSV)
    return file
