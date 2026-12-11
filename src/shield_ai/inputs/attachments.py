"""收到訊息時下載附件與連結、轉成 `InputFile`，並在這一回合保留抽出的文字（12 §2、§3.1）。

- Discord 附件網址有簽章、會過期，所以收到訊息就下載，不能等 Agent 要讀時才抓。
- 下載經過 netguard（擋內網、大小上限、逾時）。
- 原始檔案處理完就丟；抽出的文字只放在記憶體，依回合（`session_id`）保存，
  最多保留 `max_sessions` 個回合。日誌不記檔名與內容。
"""

import asyncio
import dataclasses
from collections import OrderedDict

import aiohttp
import structlog

from shield_ai.agent.inbound import AttachmentRef, InboundMessage
from shield_ai.inputs.drive import Drive, file_id
from shield_ai.inputs.files import (
    IMAGE_TOO_BIG,
    MAX_BYTES,
    MAX_FILES,
    MAX_IMAGE_BYTES,
    TOO_BIG,
    TOO_MANY,
    InputFile,
    listing,
    to_input_file,
    unprocessed,
)
from shield_ai.inputs.links import find_links, load_link
from shield_ai.safety import netguard

log = structlog.get_logger(__name__)

DOWNLOAD_TIMEOUT_S = 30.0
DOWNLOAD_FAILED = "下載失敗，請重新上傳"


async def _load(session: aiohttp.ClientSession, index: int, ref: AttachmentRef) -> InputFile:
    is_image = (ref.content_type or "").startswith("image/")
    limit = MAX_IMAGE_BYTES if is_image else MAX_BYTES
    if ref.size > limit:
        # Discord 已經告訴我們大小：超過上限就不下載
        note = IMAGE_TOO_BIG if is_image else TOO_BIG
        return InputFile(index, ref.filename, "unsupported", ref.size, note=note)
    try:
        result = await netguard.fetch(
            session, ref.url, max_bytes=limit, timeout_s=DOWNLOAD_TIMEOUT_S
        )
    except (netguard.NetguardError, aiohttp.ClientError, ValueError) as exc:
        log.warning("attachment_download_failed", index=index, error=type(exc).__name__)
        return InputFile(index, ref.filename, "unsupported", ref.size, note=DOWNLOAD_FAILED)
    if result.status >= 400:
        log.warning("attachment_download_failed", index=index, status=result.status)
        return InputFile(index, ref.filename, "unsupported", ref.size, note=DOWNLOAD_FAILED)
    file = await asyncio.to_thread(to_input_file, index, ref.filename, result.body)
    return dataclasses.replace(file, url=ref.url) if file.kind == "image" else file


class Inputs:
    def __init__(
        self, session: aiohttp.ClientSession, *, drive: Drive | None = None, max_sessions: int = 16
    ) -> None:
        """`session` 必須來自 `netguard.create_session()`，由呼叫端建立並負責關閉。

        `drive` 是 None（沒有設定 `GOOGLE_API_KEY`）時，Google 雲端連結當成一般連結抓。
        """
        self._session = session
        self._drive = drive
        self._max_sessions = max_sessions
        self._files: OrderedDict[str, tuple[InputFile, ...]] = OrderedDict()

    async def _link(self, index: int, url: str) -> InputFile:
        if self._drive is not None and (drive_id := file_id(url)) is not None:
            return await self._drive.load(index, url, drive_id)
        return await load_link(self._session, index, url)

    async def prepare(self, session_id: str, inbound: InboundMessage) -> InboundMessage:
        """下載這回合的附件與訊息裡的連結，回傳內容後面接上附件清單的 `InboundMessage`。

        沒有附件也沒有連結時原樣回傳。
        """
        sources: list[AttachmentRef | str] = [*inbound.attachments, *find_links(inbound.text)]
        if not sources:
            return inbound
        files: list[InputFile] = []
        for index, source in enumerate(sources, 1):
            # 一個一個下載：同時下載 5 個 8 MB 的檔案，主機（512 MB）的記憶體峰值太高
            if index > MAX_FILES:
                name, size = (
                    (source, 0) if isinstance(source, str) else (source.filename, source.size)
                )
                files.append(InputFile(index, name, "unsupported", size, note=TOO_MANY))
            elif isinstance(source, str):
                files.append(await self._link(index, source))
            else:
                files.append(await _load(self._session, index, source))
        log.info("attachments_loaded", kinds=[f.kind for f in files])
        self._files[session_id] = tuple(files)
        while len(self._files) > self._max_sessions:
            self._files.popitem(last=False)
        text = listing(tuple(files))
        return dataclasses.replace(
            inbound, text=f"{inbound.text}\n\n{text}" if inbound.text else text
        )

    def unprocessed(self, session_id: str) -> tuple[str, ...]:
        """回答卡頁尾列出的「未處理」附件（12 §2.1）。"""
        return unprocessed(self._files.get(session_id, ()))

    def get(self, session_id: str, index: int) -> InputFile | None:
        files = self._files.get(session_id, ())
        return files[index - 1] if 0 < index <= len(files) else None

    def drop(self, session_id: str) -> None:
        """回合結束時丟掉（等待提問回答的回合要留著，`resume` 時還會讀）。"""
        self._files.pop(session_id, None)
