"""`discord_lookup`：查 Discord 使用者、伺服器、頻道的公開資訊（06 §2.1、#215）。

`tools/` 不能 import `discord`（01 §10），所以實際查詢由 `adapters/discord/directory.py` 提供。
名稱是別人取的，結果一律標成不可信內容。
"""

import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from shield_ai.tools.base import Risk, ToolContext, ToolExample, ToolResult, ToolSpec

if TYPE_CHECKING:
    from shield_ai.tools.registry import ToolDeps

Target = Literal["user", "guild", "channel"]
Lookup = Callable[[Target, int, ToolContext], Awaitable[str | None]]
"""查一個對象；找不到、或提問者不能看時回 None（兩者不區分，不透露它存在）。"""

LABELS: dict[Target, str] = {"user": "使用者", "guild": "伺服器", "channel": "頻道"}
_ID_RE = re.compile(r"(?:<(?:@!?|#))?([0-9]{15,20})>?")
NO_GUILD = "這裡是私訊，沒有伺服器可以查。"


class DiscordLookupArgs(BaseModel):
    target: Target = Field(description="What to look up: user, guild (server) or channel")
    id: str = Field(
        default="",
        description="Discord ID (digits), or <@ID> / <#ID>. "
        "Empty = the asking user / the current server / the current channel",
    )


def _current(target: Target, ctx: ToolContext) -> int | None:
    if target == "user":
        return ctx.user.id
    if target == "guild":
        return ctx.scope.guild_id
    return ctx.scope.thread_id or ctx.scope.channel_id


def make_discord_lookup(lookup: Lookup) -> ToolSpec:
    async def run(args: DiscordLookupArgs, ctx: ToolContext) -> ToolResult:
        if args.target != "user" and ctx.scope.guild_id is None:
            return ToolResult(NO_GUILD, is_error=True)
        target_id = _current(args.target, ctx)
        if text := args.id.strip():
            match = _ID_RE.fullmatch(text)
            if match is None:
                return ToolResult("ID 格式不正確：要是 15 到 20 位數字。", is_error=True)
            target_id = int(match[1])
        assert target_id is not None
        found = await lookup(args.target, target_id, ctx)
        if found is None:
            label = LABELS[args.target]
            return ToolResult(
                f"找不到{label} {target_id}。伺服器與頻道只能查目前的伺服器裡、提問者看得到的。",
                is_error=True,
            )
        return ToolResult.untrusted(found, source="discord")

    return ToolSpec(
        name="discord_lookup",
        description=(
            "Public info about a Discord user, the current server or a channel (name, ID, member "
            "count, type)."
        ),
        when_to_use=(
            "the user asks who someone is (<@ID>), or about this server or a channel. Read-only: "
            "looks up by ID."
        ),
        when_not_to_use=(
            "sending messages or doing anything on Discord (not possible: say so). Searching by "
            "name. Names merely mentioned in chat. <:name:ID> is a custom emoji, not a target."
        ),
        examples=(
            ToolExample("「這個伺服器有幾個人」", {"target": "guild"}),
            ToolExample("「<#111222333> 是什麼頻道」", {"target": "channel", "id": "<#111222333>"}),
        ),
        args_model=DiscordLookupArgs,
        func=run,
        risk=Risk.READ_EXTERNAL,
        flag="tools.discord_lookup",
        timeout_s=10,
        parallel_safe=True,
    )


def build(deps: "ToolDeps") -> ToolSpec:
    return make_discord_lookup(deps.lookup)
