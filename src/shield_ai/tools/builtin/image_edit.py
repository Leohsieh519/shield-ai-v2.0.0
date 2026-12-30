"""`image_edit`：修改使用者這一回合上傳的圖片（06 §2.1、#125）。共用的部分見 `image.py`。

原圖要用時才經過 netguard 重新下載。
"""

import base64
import hashlib
from typing import TYPE_CHECKING

import aiohttp
import structlog
from pydantic import BaseModel, Field

from shield_ai.inputs.attachments import DOWNLOAD_TIMEOUT_S, Inputs
from shield_ai.inputs.files import MAX_IMAGE_BYTES
from shield_ai.safety import netguard
from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import ViolationLog
from shield_ai.tools.base import Risk, ToolContext, ToolResult, ToolSpec
from shield_ai.tools.builtin.image import (
    MAX_PROMPT_CHARS,
    TIMEOUT_S,
    ImageChain,
    check_prompt,
    error,
    generate,
)

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

log = structlog.get_logger(__name__)


class ImageEditArgs(BaseModel):
    id: int = Field(ge=1, description="Attachment number of the image to edit, e.g. 1 for [附件 1]")
    prompt: str = Field(
        min_length=1, max_length=MAX_PROMPT_CHARS, description="How to change the image"
    )


async def _source(web: aiohttp.ClientSession, url: str) -> bytes | None:
    """重新下載原圖；下載失敗時是 None。"""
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
    return result.body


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
            return error(
                f"沒有附件 {args.id}。修圖要請使用者在這一回合上傳圖片，之前的附件要重新上傳。"
            )
        if file.kind != "image":
            return error(f"附件 {args.id} 不是可以修改的圖片（png、jpg、webp、gif）。")
        if not file.digest:
            return error(f"附件 {args.id} 沒有經過圖片審查，現在不能修改，請使用者稍後再試。")
        if blocked := await check_prompt(moderator, violations, args.prompt, ctx):
            return blocked
        image = await _source(web, file.url)
        if image is None:
            return error(f"附件 {args.id} 下載失敗，請使用者重新上傳。")
        # 連結的主人可能在審查之後換了圖（#691）
        if hashlib.sha256(image).hexdigest() != file.digest:
            log.warning("image_source_changed")
            return error(f"附件 {args.id} 的圖片和審查時不一樣，不能修改。請使用者直接上傳圖片。")
        source = f"data:{file.media_type};base64,{base64.b64encode(image).decode()}"
        return await generate(chain, args.prompt, source)

    return ToolSpec(
        name="image_edit",
        group="images",
        keywords=(
            "圖片",
            "照片",
            "修圖",
            "改圖",
            "編輯",
            "背景",
            "去背",
            "風格",
            "image",
            "photo",
            "edit",
        ),
        loading="deferred",
        description=(
            "Edit an image the user uploaded this turn ([附件 N] in the message) and attach the "
            "result."
        ),
        when_to_use="changing an uploaded image: background, style, adding or removing objects.",
        when_not_to_use="no image was uploaded this turn: ask for one.",
        args_model=ImageEditArgs,
        func=run,
        risk=Risk.WRITE,
        flag="tools.image_edit",
        timeout_s=TIMEOUT_S,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec | None:
    if deps.images is None:
        log.warning("沒有設定 image 角色的模型，不提供 image_edit")
        return None
    return make_image_edit(deps.images, deps.inputs, deps.web, deps.moderator, deps.violations)
