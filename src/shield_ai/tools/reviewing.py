"""工具讀到的內容交給模型之前的審查（02 §4、12 §3.1）：`read_attachment` 與 `fetch_url` 共用。

使用者貼的連結不管用哪個工具打開都要審查（#691）。`fetch_url` 不去猜網址是誰給的：
不是這一回合搜尋找到的就審，少寫 `https://` 或之前回合貼過的網址也不會漏掉。
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from shield_ai.memory.session import place_id
from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import (
    ModerationEvent,
    Target,
    ViolationLog,
    cleared,
    penalty_reply,
    report,
)
from shield_ai.tools.base import ToolContext
from shield_ai.tools.pages import PageCache, same_page

if TYPE_CHECKING:
    from shield_ai.inputs.attachments import Inputs

TELL_USER = "請直接告訴使用者這個連結的內容沒有通過審查，不要改用其他方式讀。"


@dataclass(frozen=True, slots=True)
class Refusal:
    message: str
    blocked: bool
    """False：審查無法使用，不是內容有問題。"""


async def review(
    moderator: Moderator,
    violations: ViolationLog | None,
    ctx: ToolContext,
    text: str,
    *,
    target: Target,
    what: str,
) -> Refusal | None:
    """可以交給模型時回傳 None。擋下與警告都寫入審查事件；審查無法使用時不給（fail-closed）。"""
    try:
        verdict = await moderator.check(text)
    except ModerationUnavailable:
        return Refusal(f"內容審查暫時無法使用，現在不能讀取{what}。", blocked=False)
    blocked = verdict.action is Action.BLOCK
    if verdict.action is Action.ALLOW or (
        blocked and await cleared(violations, ctx.user.id, text)  # 人工標成誤判的同一段（#598）
    ):
        return None
    event = ModerationEvent(
        user_id=ctx.user.id,
        guild_id=ctx.scope.guild_id,
        channel_id=place_id(ctx.scope),
        session_id=ctx.session_id,
        target=target,
        verdict=verdict,
        content=text,
    )
    penalty = await report(violations, event)
    if not blocked:
        return None
    message = f"這段{what}內容不符合使用規範，已停止讀取這個{what}。"
    if target == "link":
        message += TELL_USER
    if penalty is not None:
        message += f"請轉告使用者：{penalty_reply(penalty)}"
    return Refusal(message, blocked=True)


class LinkReview:
    """`fetch_url` 讀到的內容要不要審查、審查的結果。"""

    def __init__(
        self,
        moderator: Moderator,
        violations: ViolationLog | None,
        inputs: "Inputs",
        pages: PageCache,
    ) -> None:
        self._moderator = moderator
        self._violations = violations
        self._inputs = inputs
        self._pages = pages

    def _key(self, session_id: str, url: str) -> int | str:
        """使用者這一回合貼的連結用附件編號，和 `read_attachment` 共用擋下的紀錄。"""
        index = self._inputs.link(session_id, url)
        return same_page(url) if index is None else index

    def stopped(self, ctx: ToolContext, url: str) -> bool:
        """這一回合已經有一段被擋下：不再讀，也不再寫事件。"""
        return self._inputs.blocked(ctx.session_id, self._key(ctx.session_id, url))

    async def check(self, ctx: ToolContext, url: str, text: str) -> str | None:
        """不能交給模型時回傳原因。"""
        key = self._key(ctx.session_id, url)
        if isinstance(key, str) and self._pages.searched(ctx.session_id, url):
            return None
        refusal = await review(
            self._moderator, self._violations, ctx, text, target="link", what="網頁"
        )
        if refusal is None:
            return None
        if refusal.blocked:
            self._inputs.block(ctx.session_id, key)
        return refusal.message
