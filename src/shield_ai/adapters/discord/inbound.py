"""`discord.Message` → 平台中立的 `InboundMessage`（docs/11-user-flows.md §1）。

- 前綴指令由 `prefix.parse_prefix_command` 解析，內容原樣保留（D15）。
- 私訊直接說話 = `問`（D12）；伺服器裡沒有前綴的訊息不處理。
- 貼上超過字數上限時 Discord 會自動變成 `message.txt` 附件，這裡把它的文字接回內容（11 §1.5）。
"""

import discord

from shield_ai.adapters.discord.prefix import parse_prefix_command
from shield_ai.agent.inbound import AttachmentRef, InboundMessage, MessageRef, Scope, UserRef

DEFAULT_PREFIXES = ("&",)
"""預設前綴；全形 `＆` 由解析器的 NFKC 處理（D9）。伺服器自訂前綴是 P2。"""

PREFIX_COMMANDS = {
    "問": "問",
    "ask": "問",
    "q": "問",
    "新對話": "新對話",
    "newchat": "新對話",
}
"""前綴可用的指令名稱與別名（D18）。其他指令在各自的 Issue 實作時再加。"""

PASTE_FILENAME = "message.txt"
MAX_PASTE_BYTES = 8 * 1024 * 1024
"""和附件大小上限相同（docs/09-deployment.md §3.3）。"""


def _is_paste(attachment: discord.Attachment) -> bool:
    return (
        attachment.filename == PASTE_FILENAME
        and (attachment.content_type or "").startswith("text/plain")
        and attachment.size <= MAX_PASTE_BYTES
    )


def _user(message: discord.Message) -> UserRef:
    author = message.author
    roles = author.roles if isinstance(author, discord.Member) else []
    return UserRef(
        id=author.id,
        display_name=author.display_name,
        role_ids=tuple(role.id for role in roles if not role.is_default()),
    )


def _scope(message: discord.Message) -> Scope:
    channel = message.channel
    guild_id = message.guild.id if message.guild else None
    if isinstance(channel, discord.Thread) and channel.parent_id is not None:
        return Scope(channel_id=channel.parent_id, guild_id=guild_id, thread_id=channel.id)
    return Scope(channel_id=channel.id, guild_id=guild_id)


async def to_inbound(message: discord.Message) -> InboundMessage | None:
    """轉成 `InboundMessage`；不是給 bot 的訊息回傳 `None`。"""
    if message.author.bot:
        return None

    pasted = [a for a in message.attachments if _is_paste(a)]
    text = message.content
    for attachment in pasted:
        body = (await attachment.read()).decode("utf-8", errors="replace")
        text = f"{text}\n{body}" if text else body

    parsed = parse_prefix_command(
        text,
        prefixes=DEFAULT_PREFIXES,
        commands=PREFIX_COMMANDS,
        is_dm=message.guild is None,
    )
    if parsed is None:
        return None

    reference = message.reference
    reply_to = (
        MessageRef(channel_id=reference.channel_id, message_id=reference.message_id)
        if reference is not None and reference.message_id is not None
        else None
    )
    return InboundMessage(
        platform="discord",
        user=_user(message),
        scope=_scope(message),
        text=parsed.content,
        attachments=tuple(
            AttachmentRef(
                id=a.id, filename=a.filename, size=a.size, url=a.url, content_type=a.content_type
            )
            for a in message.attachments
            if a not in pasted
        ),
        reply_to=reply_to,
        command=parsed.command,
        model=parsed.model,
        assistant=parsed.assistant,
    )
