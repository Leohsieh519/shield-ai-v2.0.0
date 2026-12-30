"""用現有的唯讀工具讀監看的來源（#586）：netguard、逾時、縣市比對都沿用，不另外寫一套。"""

import asyncio
import re
import uuid
from collections.abc import Mapping

from shield_ai.agent.inbound import Scope, UserRef
from shield_ai.control.flags import Flags
from shield_ai.scheduler.source import ALERTS, FORECAST, PAGE, Source, SourceError
from shield_ai.tools.base import ToolContext, ToolSpec
from shield_ai.tools.pages import PageCache

TOOLS = {ALERTS: "ncdr_alerts", FORECAST: "cwa_forecast", PAGE: "fetch_url"}
UNAVAILABLE = "目前沒有開放讀取這種來源。"
UNREADABLE = "讀不到這個來源。"
NEEDS_SCRIPT = "這個網頁要靠 JavaScript 顯示內容，讀不到，沒辦法監看。"
PARTIAL = "有些警報讀取失敗，內容不完整。"

_WRAPPER = re.compile(r"^</?untrusted_content[^\n]*\n?", re.MULTILINE)
_VOLATILE = re.compile(r"（查詢時間：[^）\n]*）|^（全文共[^\n]*）$", re.MULTILINE)
"""每次讀都不一樣、不算內容有變的部分。"""


class SourceReader:
    """`tools` 在所有工具建立之後才填：建立監看的工具自己也在那份清單裡。"""

    def __init__(self, flags: Flags, pages: PageCache) -> None:
        self._flags = flags
        self._pages = pages
        self.tools: Mapping[str, ToolSpec] = {}

    async def read(self, user_id: int, source: Source) -> str:
        spec = self.tools.get(TOOLS[source.kind])
        if spec is None or (
            spec.flag is not None
            and not await self._flags.enabled(
                spec.flag, guild_id=None, channel_id=None, user_id=user_id
            )
        ):
            raise SourceError(UNAVAILABLE)
        field = "url" if source.kind == PAGE else "region"
        args = spec.args_model.model_validate({field: source.target or None})
        # 每次都是新的編號，才不會讀到 `PageCache` 裡上一次的內容（#623）
        context = ToolContext(uuid.uuid4().hex, UserRef(user_id, ""), Scope(0, bot_dm=True))
        if source.kind == PAGE:
            # 沒變化時不呼叫任何模型，也不送審；有變化時審查的是要私訊的摘要（`scheduler/watch.py`）
            self._pages.add_searched(context.session_id, [source.target])
        try:
            async with asyncio.timeout(spec.timeout_s):
                result = await spec.func(args, context)
        except TimeoutError:
            raise SourceError(UNREADABLE) from None
        if result.is_error:
            raise SourceError(result.content)
        if source.kind == PAGE and "可能是靠 JavaScript 顯示內容的網頁" in result.content:
            raise SourceError(NEEDS_SCRIPT)
        if source.kind == ALERTS and "則警報讀取失敗" in result.content:
            # 少讀到的那幾則會被當成已經解除
            raise SourceError(PARTIAL)
        return _VOLATILE.sub("", _WRAPPER.sub("", result.content)).strip()
