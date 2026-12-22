"""Google 雲端公開連結 → `InputFile`（12 §3）。

- 只用 Drive API + API key，只讀得到「知道連結的任何人都能檢視」的檔案。
- 文件、簡報匯出成純文字；試算表匯出成 CSV（Drive API 只匯出第一個工作表）。
- 經過 netguard（大小上限、逾時）。金鑰照 Drive API 的規定放在 `key` 查詢參數，
  完整網址含金鑰，所以不寫進日誌、錯誤訊息或 `InputFile`。
"""

import asyncio
import dataclasses
import json
import re

import aiohttp
import structlog
from yarl import URL

from shield_ai.inputs.files import CSV, MAX_BYTES, TOO_BIG, InputFile, to_input_file
from shield_ai.safety import netguard

log = structlog.get_logger(__name__)

DRIVE_API = "https://www.googleapis.com/drive/v3/files"

NOT_SHARED = "這個 Google 雲端檔案沒有公開分享。請把分享設定改成「知道連結的任何人」"
FOLDER = "暫不支援 Google 雲端資料夾，請貼個別檔案的連結"
UNSUPPORTED = "不支援這種 Google 雲端檔案"
FAILED = "Google 雲端暫時讀不到這個檔案，請稍後再試"
FIRST_SHEET = "只讀得到第一個工作表"

_HOSTS = {"drive.google.com", "docs.google.com"}
_FILE = re.compile(r"/(?:file|document|spreadsheets|presentation)(?:/u/\d+)?/d/([\w-]{20,})")
"""登入多個 Google 帳號時，網址中間會多 `/u/<第幾個帳號>`。"""
_FOLDER = re.compile(r"/folders/[\w-]{20,}")
_APPS = "application/vnd.google-apps."
_EXPORTS = {
    # Google 格式 → (匯出格式, 類型名稱)
    f"{_APPS}document": ("text/plain", "Google 文件"),
    f"{_APPS}spreadsheet": (CSV, "Google 試算表"),
    f"{_APPS}presentation": ("text/plain", "Google 簡報"),
}

FOLDER_ID = ""
"""`file_id` 回傳這個值代表連結是資料夾。"""


def file_id(url: str) -> str | None:
    """Google 雲端連結的檔案 ID；資料夾回傳 `FOLDER_ID`，不是 Google 雲端連結回傳 None。"""
    try:
        parsed = URL(url)
    except ValueError:  # 例如連接埠不是數字：當成一般連結，由 `load_link` 列為讀取失敗
        return None
    if parsed.host not in _HOSTS:
        return None
    if _FOLDER.search(parsed.path):
        return FOLDER_ID
    match = _FILE.search(parsed.path)
    if match:
        return match[1]
    # 舊格式：drive.google.com/open?id=… 與 uc?id=…
    value = parsed.query.get("id", "")
    return value if re.fullmatch(r"[\w-]{20,}", value) else None


class _Failed(Exception):
    def __init__(self, note: str) -> None:
        self.note = note


class Drive:
    def __init__(self, web: aiohttp.ClientSession, api_key: str, *, base_url: str = DRIVE_API):
        """`web` 必須來自 `netguard.create_session()`。"""
        self._web = web
        self._api_key = api_key
        self._base_url = base_url

    async def _get(self, path: str, params: dict[str, str], *, not_found: str) -> bytes:
        url = URL(self._base_url + path).with_query({**params, "key": self._api_key})
        try:
            result = await netguard.fetch(self._web, str(url), max_bytes=MAX_BYTES)
        except netguard.NetguardError as exc:
            # netguard 的訊息是固定的中文原因，不含網址
            raise _Failed(f"Google 雲端讀取失敗：{exc}") from None
        except (aiohttp.ClientError, ValueError) as exc:
            # 只記錯誤類型：aiohttp 的錯誤訊息可能帶著含金鑰的網址
            log.warning("drive_failed", error=type(exc).__name__)
            raise _Failed(FAILED) from None
        if result.status in (403, 404):
            raise _Failed(not_found)
        if result.status >= 400:
            log.warning("drive_failed", status=result.status)
            raise _Failed(FAILED)
        return result.body

    async def load(self, index: int, url: str, drive_id: str) -> InputFile:
        """`drive_id` 是 `file_id(url)` 的結果。"""
        if drive_id == FOLDER_ID:
            return InputFile(index, url, "unsupported", 0, note=FOLDER)
        try:
            return await self._load(index, url, drive_id)
        except _Failed as failed:
            return InputFile(index, url, "unsupported", 0, note=failed.note)
        except ValueError:  # 中繼資料不是 JSON
            log.warning("drive_bad_metadata")
            return InputFile(index, url, "unsupported", 0, note=FAILED)

    async def _load(self, index: int, url: str, drive_id: str) -> InputFile:
        common = {"supportsAllDrives": "true"}
        meta = json.loads(
            await self._get(
                f"/{drive_id}", {**common, "fields": "name,mimeType,size"}, not_found=NOT_SHARED
            )
        )
        name, mime = str(meta.get("name") or url), str(meta.get("mimeType", ""))
        if mime == f"{_APPS}folder":
            return InputFile(index, name, "unsupported", 0, note=FOLDER)
        if mime in _EXPORTS:
            export, label = _EXPORTS[mime]
            body = await self._get(f"/{drive_id}/export", {"mimeType": export}, not_found=FAILED)
            file = await asyncio.to_thread(to_input_file, index, name, body)
            if file.kind != "text":
                return file
            note = "；".join(n for n in (file.note, FIRST_SHEET if export == CSV else "") if n)
            media_type = CSV if export == CSV else ""
            return dataclasses.replace(file, label=label, media_type=media_type, note=note)
        if mime.startswith(_APPS):
            return InputFile(index, name, "unsupported", 0, note=UNSUPPORTED)
        if int(meta.get("size", 0)) > MAX_BYTES:
            return InputFile(index, name, "unsupported", int(meta["size"]), note=TOO_BIG)
        body = await self._get(f"/{drive_id}", {**common, "alt": "media"}, not_found=NOT_SHARED)
        file = await asyncio.to_thread(to_input_file, index, name, body)
        if file.kind == "text" and mime == CSV:
            return dataclasses.replace(file, media_type=CSV)
        return file
