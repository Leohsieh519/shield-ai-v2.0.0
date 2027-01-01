"""`discord.Message` → 平台中立的 `InboundMessage`（docs/11-user-flows.md §1）。

- 前綴指令由 `prefix.parse_prefix_command` 解析，內容原樣保留（D15）。
- 私訊直接說話 = `問`（D12）；伺服器裡沒有前綴的訊息不處理。
- 貼上超過字數上限時 Discord 會自動變成 `message.txt` 附件，這裡把它的文字接回內容（11 §1.5）。
"""

from collections.abc import Awaitable, Callable, Sequence

import discord
import structlog

from shield_ai.adapters.discord.errors import DISCORD_ERRORS, reason
from shield_ai.adapters.discord.prefix import (
    ASK,
    ASSISTANTS,
    HELP,
    INCOGNITO,
    MEMORY,
    NEW_CHAT,
    SETTINGS,
    SKILLS,
    TASKS,
    ParsedCommand,
    parse_prefix_command,
)
from shield_ai.agent.inbound import AttachmentRef, InboundMessage, MessageRef, Scope, UserRef

DEFAULT_PREFIXES = ("&",)
"""預設前綴；全形 `＆` 由解析器的 NFKC 處理（D9）。伺服器自訂前綴見 `server.py`（D10）。"""

PrefixLookup = Callable[[int | None], Awaitable[Sequence[str]]]
"""`guild_id`（私訊是 None）→ 那裡可用的前綴（`ServerSettings.prefixes`）。"""


async def default_prefixes(guild_id: int | None) -> Sequence[str]:
    """沒有伺服器設定時（測試、沒有啟用 Agent）用的 `PrefixLookup`。"""
    return DEFAULT_PREFIXES


PREFIX_COMMANDS = {
    "問": "問",
    "ask": "問",
    "q": "問",
    NEW_CHAT: NEW_CHAT,
    "newchat": NEW_CHAT,
    INCOGNITO: INCOGNITO,
    MEMORY: MEMORY,
    HELP: HELP,
    SETTINGS: SETTINGS,
    TASKS: TASKS,
    ASSISTANTS: ASSISTANTS,
    SKILLS: SKILLS,
    "skill": SKILLS,
}
"""前綴可用的指令名稱與別名（D18）。其他指令在各自的 Issue 實作時再加。"""

log = structlog.get_logger(__name__)

PASTE_FILENAME = "message.txt"
MAX_PASTE_BYTES = 8 * 1024 * 1024
"""和附件大小上限相同（docs/09-deployment.md §3.3）。"""


def _is_paste(attachment: discord.Attachment) -> bool:
    return (
        attachment.filename == PASTE_FILENAME
        and (attachment.content_type or "").startswith("text/plain")
        and attachment.size <= MAX_PASTE_BYTES
    )


def attachment_ref(attachment: discord.Attachment) -> AttachmentRef:
    return AttachmentRef(
        id=attachment.id,
        filename=attachment.filename,
        size=attachment.size,
        url=attachment.url,
        content_type=attachment.content_type,
    )


def user_ref(author: discord.User | discord.Member) -> UserRef:
    """訊息作者或下 Slash 指令的人 → `UserRef`。"""
    roles = author.roles if isinstance(author, discord.Member) else []
    return UserRef(
        id=author.id,
        display_name=author.display_name,
        role_ids=tuple(role.id for role in roles if not role.is_default()),
    )


def scope_of(
    channel: discord.abc.Snowflake, guild_id: int | None, *, bot_dm: bool = False
) -> Scope:
    """訊息或 Slash 指令所在的頻道 → `Scope`；`&問` 和 `/新對話` 都用這個，才會對到同一段對話。"""
    if isinstance(channel, discord.Thread) and channel.parent_id is not None:
        return Scope(channel_id=channel.parent_id, guild_id=guild_id, thread_id=channel.id)
    return Scope(channel_id=channel.id, guild_id=guild_id, bot_dm=bot_dm)


def parse(text: str, prefixes: Sequence[str], *, is_dm: bool) -> ParsedCommand | None:
    return parse_prefix_command(text, prefixes=prefixes, commands=PREFIX_COMMANDS, is_dm=is_dm)


async def to_inbound(
    message: discord.Message,
    prefixes: Sequence[str] = DEFAULT_PREFIXES,
    *,
    ask_text: str | None = None,
) -> InboundMessage | None:
    """轉成 `InboundMessage`；不是給 bot 的訊息回傳 `None`。

    `prefixes` 是這則訊息所在地方可用的前綴（伺服器自訂前綴，D10）。
    `ask_text` 有值時不看前綴，直接當成 `問` 這段內容（`@bot 內容`，11 §1.4）。
    """
    if message.author.bot:
        return None
    is_dm = message.guild is None
    text = message.content if ask_text is None else ask_text
    # 伺服器裡有打字時，前綴一定在打的字裡：沒有前綴就不用下載 message.txt，
    # 避免和 bot 無關的長文貼上（最多 8 MB）也被讀進記憶體。
    if (
        ask_text is None
        and not is_dm
        and text.strip()
        and parse(text, prefixes, is_dm=False) is None
    ):
        return None

    pasted: list[discord.Attachment] = []
    for attachment in message.attachments:
        if not _is_paste(attachment):
            continue
        try:
            body = (await attachment.read()).decode("utf-8", errors="replace")
        except DISCORD_ERRORS as exc:
            # 例如附件已被刪除：當成一般附件留著，不記內容。
            log.warning("讀取 message.txt 失敗", status=reason(exc), attachment_id=attachment.id)
            continue
        pasted.append(attachment)
        text = f"{text}\n{body}" if text else body

    parsed = (
        ParsedCommand(ASK, text) if ask_text is not None else parse(text, prefixes, is_dm=is_dm)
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
        user=user_ref(message.author),
        # bot 只收得到和自己的私訊（不在群組私訊裡），所以沒有 guild 就是 bot 私訊
        scope=scope_of(message.channel, message.guild.id if message.guild else None, bot_dm=is_dm),
        text=parsed.content,
        attachments=tuple(attachment_ref(a) for a in message.attachments if a not in pasted),
        reply_to=reply_to,
        command=parsed.command,
        model=parsed.model,
        assistant=parsed.assistant,
    )
