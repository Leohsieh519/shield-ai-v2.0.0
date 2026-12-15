"""`image_gen` / `image_edit`：生圖、修圖（docs/06-skills-extensions-tools.md §2.1、#125）。

- 用 `image` 角色的模型（主要模型失敗時依序換備援）；沒有設定這個角色時不註冊。
- 提示詞送出前先經過內容審查，審查無法使用時不生圖（fail-closed，02 §4.3）。
- 供應商回傳的網址直接交給 Discord 顯示（`FileProduced.url`），不在本機落地（09 §2）。
- 修圖的原圖是使用者這一回合上傳的圖片附件，要用時才經過 netguard 重新下載。
- 生圖結果的影像審查（`moderation_image`）還沒有實作，02 §4.1 列為可選。
"""

import base64
import secrets
from collections.abc import Callable, Sequence

import aiohttp
import structlog
from pydantic import BaseModel, Field

from shield_ai.agent.events import FileProduced
from shield_ai.inputs.attachments import DOWNLOAD_TIMEOUT_S, Inputs
from shield_ai.inputs.files import MAX_IMAGE_BYTES
from shield_ai.memory.session import place_id
from shield_ai.providers.base import ImageProvider, ProviderError
from shield_ai.safety import netguard
from shield_ai.safety.moderation.base import ModerationUnavailable
from shield_ai.safety.moderation.categories import Action
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import ModerationEvent, ViolationLog, report
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec

log = structlog.get_logger(__name__)

ImageChain = Callable[[], Sequence[ImageProvider]]
"""`image` 角色目前的主要模型與備援；每次呼叫都重讀，`/admin` 改了不用重啟。"""

MAX_PROMPT_CHARS = 2000
TIMEOUT_S = 180
"""工具的時限：生圖一張常要 30 秒以上，主要模型逾時還要換備援。"""


class ImageGenArgs(BaseModel):
    prompt: str = Field(
        min_length=1,
        max_length=MAX_PROMPT_CHARS,
        description="What to draw: subject, style, composition, colors",
    )


class ImageEditArgs(BaseModel):
    id: int = Field(ge=1, description="Attachment number of the image to edit, e.g. 1 for [附件 1]")
    prompt: str = Field(
        min_length=1, max_length=MAX_PROMPT_CHARS, description="How to change the image"
    )


def _error(message: str) -> ToolResult:
    return ToolResult(message, is_error=True)


async def _blocked(
    moderator: Moderator | None, violations: ViolationLog | None, prompt: str, ctx: ToolContext
) -> ToolResult | None:
    """提示詞的審查；`moderator` 是 None 時不審查（只限本機開發）。擋下與警告都寫入審查事件。"""
    if moderator is None:
        return None
    try:
        verdict = await moderator.check(prompt)
    except ModerationUnavailable:
        return _error("內容審查暫時無法使用，現在不能生圖。")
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
        return _error("這個提示詞不符合使用規範，無法生圖。")
    return None


async def _generate(chain: ImageChain, prompt: str, image: str | None = None) -> ToolResult:
    providers = chain()
    if not providers:
        return _error("目前沒有可用的生圖模型。")
    for provider in providers:
        try:
            url = await provider.generate(prompt, image=image)
        except ProviderError as exc:
            log.warning("image_provider_failed", provider=repr(provider), error=str(exc))
            if exc.retryable:
                continue
            return _error(f"生圖失敗：{exc}")
        file = FileProduced(f"image-{secrets.token_hex(4)}.png", url=url)
        return ToolResult("圖片已產生，會附在回答上。不用在回答裡貼網址。", files=(file,))
    return _error("生圖模型暫時無法使用，請稍後再試。")


async def _source(web: aiohttp.ClientSession, url: str, media_type: str) -> str | None:
    """重新下載原圖，轉成 `data:` URI；下載失敗時是 None。"""
    try:
        result = await netguard.fetch(
            web, url, max_bytes=MAX_IMAGE_BYTES, timeout_s=DOWNLOAD_TIMEOUT_S
        )
    except (netguard.NetguardError, aiohttp.ClientError, ValueError) as exc:
        log.warning("image_source_download_failed", error=type(exc).__name__)
        return None
    if result.status >= 400:
        log.warning("image_source_download_failed", status=result.status)
        return None
    return f"data:{media_type};base64,{base64.b64encode(result.body).decode()}"


def make_image_gen(
    chain: ImageChain, moderator: Moderator | None, violations: ViolationLog | None = None
) -> ToolSpec:
    async def run(args: ImageGenArgs, ctx: ToolContext) -> ToolResult:
        if blocked := await _blocked(moderator, violations, args.prompt, ctx):
            return blocked
        return await _generate(chain, args.prompt)

    return ToolSpec(
        name="image_gen",
        description="Draw a new image from a text description and attach it to the answer. "
        "Use it when the user asks for a picture.",
        args_model=ImageGenArgs,
        func=run,
        risk=Risk.WRITE,
        flag="tools.image_gen",
        timeout_s=TIMEOUT_S,
        parallel_safe=True,
    )


def make_image_edit(
    chain: ImageChain,
    inputs: Inputs,
    web: aiohttp.ClientSession,
    moderator: Moderator | None,
    violations: ViolationLog | None = None,
) -> ToolSpec:
    """`web` 必須來自 `netguard.create_session()`。"""

    async def run(args: ImageEditArgs, ctx: ToolContext) -> ToolResult:
        file = inputs.get(ctx.session_id, args.id)
        if file is None:
            return _error(
                f"沒有附件 {args.id}。修圖要請使用者在這一回合上傳圖片，之前的附件要重新上傳。"
            )
        if file.kind != "image":
            return _error(f"附件 {args.id} 不是可以修改的圖片（png、jpg、webp、gif）。")
        if blocked := await _blocked(moderator, violations, args.prompt, ctx):
            return blocked
        image = await _source(web, file.url, file.media_type)
        if image is None:
            return _error(f"附件 {args.id} 下載失敗，請使用者重新上傳。")
        return await _generate(chain, args.prompt, image)

    return ToolSpec(
        name="image_edit",
        description=(
            "Edit an image the user uploaded this turn ([附件 N] in the message) and attach the "
            "result, e.g. change the background or style, add or remove objects."
        ),
        args_model=ImageEditArgs,
        func=run,
        risk=Risk.WRITE,
        flag="tools.image_edit",
        timeout_s=TIMEOUT_S,
        parallel_safe=True,
    )
