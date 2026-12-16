"""`image_gen` / `image_edit` 共用的部分：生圖、修圖（06 §2.1、#125）。

- 用 `image` 角色的模型（主要模型失敗時依序換備援）；沒有設定這個角色時不註冊。
- 提示詞送出前先經過內容審查，審查無法使用時不生圖（fail-closed，02 §4.3）。
- 供應商回傳的網址直接交給 Discord 顯示（`FileProduced.url`），不在本機落地（09 §2）。
- 修圖的原圖是使用者這一回合上傳的圖片附件，要用時才經過 netguard 重新下載。
- 生圖結果的影像審查（`moderation_image`）還沒有實作，02 §4.1 列為可選。
"""

import secrets
from collections.abc import Callable, Sequence

import structlog

from shield_ai.agent.events import FileProduced
from shield_ai.memory.session import place_id
from shield_ai.providers.base import ImageProvider, ProviderError
from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import ModerationEvent, ViolationLog, report
from shield_ai.tools.base import ToolContext, ToolResult

log = structlog.get_logger(__name__)

ImageChain = Callable[[], Sequence[ImageProvider]]
"""`image` 角色目前的主要模型與備援；每次呼叫都重讀，`/admin` 改了不用重啟。"""

MAX_PROMPT_CHARS = 2000
TIMEOUT_S = 180
"""工具的時限：生圖一張常要 30 秒以上，主要模型逾時還要換備援。"""


def error(message: str) -> ToolResult:
    return ToolResult(message, is_error=True)


async def check_prompt(
    moderator: Moderator | None, violations: ViolationLog | None, prompt: str, ctx: ToolContext
) -> ToolResult | None:
    """提示詞的審查；`moderator` 是 None 時不審查（只限本機開發）。擋下與警告都寫入審查事件。"""
    if moderator is None:
        return None
    try:
        verdict = await moderator.check(prompt)
    except ModerationUnavailable:
        return error("內容審查暫時無法使用，現在不能生圖。")
    if verdict.action is not Action.ALLOW:
        event = ModerationEvent(
            user_id=ctx.user.id,
            guild_id=ctx.scope.guild_id,
            channel_id=place_id(ctx.scope),
            session_id=ctx.session_id,
            target="image_prompt",
            verdict=verdict,
            content=prompt,
        )
        await report(violations, event)
    if verdict.action is Action.BLOCK:
        return error("這個提示詞不符合使用規範，無法生圖。")
    return None


async def generate(chain: ImageChain, prompt: str, image: str | None = None) -> ToolResult:
    providers = chain()
    if not providers:
        return error("目前沒有可用的生圖模型。")
    for provider in providers:
        try:
            url = await provider.generate(prompt, image=image)
        except ProviderError as exc:
            log.warning("image_provider_failed", provider=repr(provider), error=str(exc))
            if exc.retryable:
                continue
            return error(f"生圖失敗：{exc}")
        file = FileProduced(f"image-{secrets.token_hex(4)}.png", url=url)
        return ToolResult("圖片已產生，會附在回答上。不用在回答裡貼網址。", files=(file,))
    return error("生圖模型暫時無法使用，請稍後再試。")
