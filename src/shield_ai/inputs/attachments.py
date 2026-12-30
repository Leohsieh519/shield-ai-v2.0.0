"""收到訊息時下載附件與連結、轉成 `InputFile`，並在這一回合保留抽出的文字（12 §2、§3.1）。

- Discord 附件網址有簽章、會過期，所以收到訊息就下載，不能等 Agent 要讀時才抓。
- 下載經過 netguard（擋內網、大小上限、逾時）。
- 圖片先經過 `moderation_image` 審查（fail-closed，02 §4.3）：通過的原圖留在記憶體，
  由 Agent 在回合開始時取走（`take_images`）交給模型，不存 DB、不進對話記憶、不進日誌（#127）。
  被擋的列為未處理，連同判定交給 Agent 寫審查事件（`take_blocked`）；
  沒有審查到（沒設定、審查失敗）的不交給模型，頁尾註明原因。
- 其他原始檔案處理完就丟；抽出的文字在記憶體依回合（`session_id`）保存，最多保留
  `max_sessions` 個回合。回答完成時 Agent 把讀得到文字的附件跟著對話存進 DB（`to_store`），
  之後的回合用 `stored` 讀。附件編號整段對話連續（#126）。日誌不記檔名與內容。
"""

import asyncio
import dataclasses
import hashlib
from collections import OrderedDict
from collections.abc import Awaitable, Callable

import aiohttp
import structlog

from shield_ai.agent.inbound import AttachmentRef, InboundMessage, Scope
from shield_ai.inputs.drive import Drive, file_id
from shield_ai.inputs.files import (
    IMAGE_READY,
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
from shield_ai.memory.session import ConversationMemory
from shield_ai.providers.base import ImagePart
from shield_ai.safety import netguard
from shield_ai.safety.moderation.categories import Category
from shield_ai.safety.moderation.moderator import IMAGE_NOT_CONFIGURED, Moderator, Verdict
from shield_ai.storage.conversations import StoredAttachment
from shield_ai.tools.pages import same_page

log = structlog.get_logger(__name__)

DOWNLOAD_TIMEOUT_S = 30.0
DOWNLOAD_FAILED = "下載失敗，請重新上傳"
CLEARED = "內容超過保存上限已經清除，請使用者重新上傳"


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
        self,
        session: aiohttp.ClientSession,
        *,
        drive: Drive | None = None,
        memory: ConversationMemory | None = None,
        moderator: Moderator | None = None,
        image_cleared: Callable[[int, str], Awaitable[bool]] | None = None,
        max_sessions: int = 16,
    ) -> None:
        """`session` 必須來自 `netguard.create_session()`，由呼叫端建立並負責關閉。

        `moderator` 是 None（本機開發沒有審查）時圖片一律不交給模型（fail-closed）。
        `image_cleared(user_id, digest)`：這張圖片是不是人工標成誤判、可以放行（#691）。

        `drive` 是 None（沒有設定 `GOOGLE_API_KEY`）時，Google 雲端連結當成一般連結抓。
        `memory` 是 None 時附件每回合從 1 編號，也讀不到之前回合的附件。
        """
        self._session = session
        self._drive = drive
        self._memory = memory
        self._max_sessions = max_sessions
        self._moderator = moderator
        self._image_cleared = image_cleared
        self._files: OrderedDict[str, tuple[InputFile, ...]] = OrderedDict()
        self._images: dict[str, tuple[tuple[int, ImagePart], ...]] = {}
        self._rejected: dict[str, tuple[tuple[ImagePart, Verdict], ...]] = {}
        self._blocked: OrderedDict[str, set[int | str]] = OrderedDict()

    async def _link(self, index: int, url: str) -> InputFile:
        if self._drive is not None and (drive_id := file_id(url)) is not None:
            return await self._drive.load(index, url, drive_id)
        return await load_link(self._session, index, url)

    async def prepare(
        self,
        session_id: str,
        inbound: InboundMessage,
        *,
        incognito: bool = False,
        link_text: str | None = None,
    ) -> InboundMessage:
        """下載這回合的附件與訊息裡的連結，回傳內容後面接上附件清單的 `InboundMessage`。

        沒有附件也沒有連結時原樣回傳。`incognito` 的回合不讀對話紀錄，從 1 編號。
        `link_text` 是要找連結的文字，None 時是 `inbound.text`：前面接了引用或回答卡時，
        使用者自己的連結要排在前面，回答卡列出的來源不用重新下載（#550）。
        """
        links = find_links(inbound.text if link_text is None else link_text)
        sources: list[AttachmentRef | str] = [*inbound.attachments, *links]
        if not sources:
            return inbound
        # 等待提問回答時上傳的檔案（`ask_user` 的 `file`，#265）：接在這回合已有的附件後面
        earlier = self._files.get(session_id, ())
        start = 1
        if self._memory is not None and not incognito:
            try:
                start = await self._memory.next_attachment_seq(inbound.user.id, inbound.scope)
            except Exception as exc:
                # 和 Agent 讀對話紀錄失敗時一樣照常回答，只是編號從 1 開始
                log.warning("attachment_seq_failed", error=type(exc).__name__)
        if earlier:
            start = max(start, max(f.index for f in earlier) + 1)
        files: list[InputFile] = []
        for position, source in enumerate(sources, 1):
            index = start + position - 1
            # 一個一個下載：同時下載 5 個 8 MB 的檔案，主機（512 MB）的記憶體峰值太高
            if position > MAX_FILES:
                name, size = (
                    (source, 0) if isinstance(source, str) else (source.filename, source.size)
                )
                files.append(InputFile(index, name, "unsupported", size, note=TOO_MANY))
            elif isinstance(source, str):
                files.append(await self._link(index, source))
            else:
                files.append(await _load(self._session, index, source))
        images: list[tuple[int, ImagePart]] = []
        rejected: list[tuple[ImagePart, Verdict]] = []
        for position, file in enumerate(files):
            if file.kind == "image":
                files[position] = await self._check_image(file, images, rejected, inbound.user.id)
        log.info("attachments_loaded", kinds=[f.kind for f in files])
        self._files[session_id] = (*earlier, *files)
        if images:
            self._images[session_id] = tuple(images)
        if rejected:
            self._rejected[session_id] = tuple(rejected)
        while len(self._files) > self._max_sessions:
            dropped, _ = self._files.popitem(last=False)
            self._images.pop(dropped, None)
            self._rejected.pop(dropped, None)
        text = listing(tuple(files))
        return dataclasses.replace(
            inbound, text=f"{inbound.text}\n\n{text}" if inbound.text else text
        )

    async def _check_image(
        self,
        file: InputFile,
        images: list[tuple[int, ImagePart]],
        rejected: list[tuple[ImagePart, Verdict]],
        user_id: int,
    ) -> InputFile:
        """審查通過的放進 `images`、被擋下的判定放進 `rejected`；
        回傳不帶原圖、註明處理結果的 `InputFile`。"""
        image = ImagePart(file.media_type, file.data)
        file = dataclasses.replace(file, data=b"")
        if self._moderator is None:
            return dataclasses.replace(file, note=IMAGE_NOT_CONFIGURED)
        check = await self._moderator.check_image(image.media_type, image.data)
        digest = hashlib.sha256(image.data).hexdigest()
        if check.allowed or await self._released(user_id, digest, check.verdict):
            images.append((file.index, image))
            return dataclasses.replace(file, note=IMAGE_READY, digest=digest)
        if check.verdict is not None:
            rejected.append((image, check.verdict))
            # 被擋下的圖片 image_edit 也不能用
            return dataclasses.replace(file, kind="unsupported", note=check.reason or "")
        return dataclasses.replace(file, note=check.reason or "")

    async def _released(self, user_id: int, digest: str, verdict: Verdict | None) -> bool:
        """被擋下的是不是人工標成誤判的同一張圖。這次判成 `minors` 的不放行；
        查不到就照審查結果擋下（fail-closed）。"""
        if verdict is None or Category.MINORS in verdict.categories or self._image_cleared is None:
            return False
        try:
            found = await self._image_cleared(user_id, digest)
        except Exception as exc:
            log.error("moderation_cleared_check_failed", error=type(exc).__name__)
            return False
        if found:
            log.info("moderation_image_cleared", user_id=user_id)
        return found

    def take_images(self, session_id: str) -> tuple[tuple[int, ImagePart], ...]:
        """這回合審查通過的圖片（附件編號, 圖片）；取走後就不再留在這裡。"""
        return self._images.pop(session_id, ())

    def take_blocked(self, session_id: str) -> tuple[tuple[ImagePart, Verdict], ...]:
        """這回合被審查擋下的圖片（圖片, 判定），Agent 用來寫審查事件；取走後就清掉。
        沒有審查到（沒設定、審查失敗）的不是違規，不在這裡。"""
        return self._rejected.pop(session_id, ())

    def unprocessed(self, session_id: str) -> tuple[str, ...]:
        """回答卡頁尾列出的「未處理」附件（12 §2.1）。"""
        return unprocessed(self._files.get(session_id, ()))

    def get(self, session_id: str, index: int) -> InputFile | None:
        """這一回合（或等待提問回答的回合）的附件。"""
        return next((f for f in self._files.get(session_id, ()) if f.index == index), None)

    async def stored(self, user_id: int, scope: Scope, index: int) -> InputFile | None:
        """目前對話之前回合保存的附件（12 §3.1）。"""
        if self._memory is None:
            return None
        found = await self._memory.attachment(user_id, scope, index)
        if found is None:
            return None
        if found.text is None:
            return InputFile(index, found.name, "unsupported", found.size, note=CLEARED)
        return InputFile(
            index,
            found.name,
            "text" if found.kind == "text" else "pdf",
            found.size,
            media_type=found.media_type,
            text=found.text,
            note=found.note,
            label=found.label,
            pages=found.pages,
        )

    def to_store(self, session_id: str) -> tuple[StoredAttachment, ...]:
        """這回合讀得到文字的附件，回答完成時跟著對話存進 DB；圖片與未處理的不存。"""
        return tuple(
            StoredAttachment(
                f.index,
                f.name,
                f.kind,
                f.size,
                f.text,
                label=f.label,
                media_type=f.media_type,
                note=f.note,
                pages=f.pages,
            )
            for f in self._files.get(session_id, ())
            if f.kind in ("text", "pdf") and f.text
        )

    def link(self, session_id: str, url: str) -> int | None:
        """這回合使用者貼的連結是第幾個附件；不是他貼的回傳 None（#691）。"""
        page = same_page(url)
        files = self._files.get(session_id, ())
        return next((f.index for f in files if f.linked and same_page(f.name) == page), None)

    def block(self, session_id: str, key: int | str) -> None:
        """這回合這個附件（編號）或網頁（網址）有一段被審查擋下：這回合不再讀它的其他段落，
        所以每個附件每回合最多一筆審查事件、算一次違規（#138）。"""
        self._blocked.setdefault(session_id, set()).add(key)
        while len(self._blocked) > self._max_sessions:
            self._blocked.popitem(last=False)

    def blocked(self, session_id: str, key: int | str) -> bool:
        return key in self._blocked.get(session_id, ())

    def drop(self, session_id: str) -> None:
        """回合結束時丟掉（等待提問回答的回合要留著，`resume` 時還會讀）。"""
        self._files.pop(session_id, None)
        self._images.pop(session_id, None)
        self._rejected.pop(session_id, None)
        self._blocked.pop(session_id, None)
