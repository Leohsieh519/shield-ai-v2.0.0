"""`image_gen`：依文字描述生圖（06 §2.1、#125）。共用的部分見 `image.py`。"""

from typing import TYPE_CHECKING

import structlog
from pydantic import BaseModel, Field

from shield_ai.safety.moderation.moderator import Moderator
from shield_ai.safety.moderation.violations import ViolationLog
from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec
from shield_ai.tools.builtin.image import (
    MAX_PROMPT_CHARS,
    TIMEOUT_S,
    ImageChain,
    check_prompt,
    generate,
)

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

log = structlog.get_logger(__name__)


class ImageGenArgs(BaseModel):
    prompt: str = Field(
        min_length=1,
        max_length=MAX_PROMPT_CHARS,
        description="What to draw: subject, style, composition, colors",
    )


def make_image_gen(
    chain: ImageChain, moderator: Moderator | None, violations: ViolationLog | None = None
) -> ToolSpec:
    async def run(args: ImageGenArgs, ctx: ToolContext) -> ToolResult:
        if blocked := await check_prompt(moderator, violations, args.prompt, ctx):
            return blocked
        return await generate(chain, args.prompt)

    return ToolSpec(
        name="image_gen",
        description="Draw a new image from a text description and attach it to the answer.",
        when_to_use="the user asks for a picture, illustration or drawing.",
        when_not_to_use="changing an image the user uploaded: use image_edit.",
        examples=(
            ToolExample(
                "「畫一隻在海邊衝浪的柴犬，水彩風」",
                {"prompt": "柴犬在海邊衝浪，水彩風格，明亮的色調"},
            ),
        ),
        args_model=ImageGenArgs,
        func=run,
        risk=Risk.WRITE,
        flag="tools.image_gen",
        timeout_s=TIMEOUT_S,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec | None:
    if deps.images is None:
        # 之後在 /admin 設定 image 角色，要重啟才會提供
        log.warning("沒有設定 image 角色的模型，不提供 image_gen")
        return None
    return make_image_gen(deps.images, deps.moderator, deps.violations)
