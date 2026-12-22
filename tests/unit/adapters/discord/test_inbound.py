"""discord.Message → InboundMessage：前綴、私訊、message.txt 附件（11 §1.5、D12、D14、D15）。"""

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock

import aiohttp
import discord
import pytest

from shield_ai.adapters.discord.inbound import MAX_PASTE_BYTES, to_inbound
from shield_ai.agent.inbound import AttachmentRef, MessageRef, Scope

CODE_MESSAGE = "&問 幫我看這段程式哪裡錯\n```python\ndef f(x):\n    return x*2\n```"


@dataclass
class FakeAttachment:
    filename: str
    body: bytes = b""
    content_type: str | None = "text/plain; charset=utf-8"
    id: int = 900
    url: str = "https://cdn.discordapp.com/attachments/1/2/file"
    size: int = -1
    reads: int = 0
    fail: Exception | None = None

    def __post_init__(self) -> None:
        if self.size < 0:
            self.size = len(self.body)

    async def read(self) -> bytes:
        self.reads += 1
        if self.fail is not None:
            raise self.fail
        return self.body

    def __hash__(self) -> int:
        return self.id


@dataclass
class FakeMessage:
    content: str
    guild: Any = None
    attachments: list[FakeAttachment] = field(default_factory=list)
    author: Any = None
    channel: Any = None
    reference: Any = None

    def __post_init__(self) -> None:
        if self.author is None:
            self.author = _user(bot=False)
        if self.channel is None:
            self.channel = MagicMock(spec=discord.TextChannel, id=20)


def _user(*, bot: bool) -> Any:
    user = MagicMock(spec=discord.User, id=7, display_name="小明")
    user.bot = bot
    return user


def _guild() -> Any:
    return MagicMock(spec=discord.Guild, id=30)


async def _convert(message: FakeMessage) -> Any:
    return await to_inbound(message)  # type: ignore[arg-type]


async def test_content_is_preserved_verbatim() -> None:
    inbound = await _convert(FakeMessage(CODE_MESSAGE, guild=_guild()))
    assert inbound.command == "問"
    assert inbound.text == "幫我看這段程式哪裡錯\n```python\ndef f(x):\n    return x*2\n```"
    assert inbound.platform == "discord"
    assert inbound.scope == Scope(channel_id=20, guild_id=30)
    assert inbound.user.id == 7 and inbound.user.display_name == "小明"


@pytest.mark.parametrize(
    ("content", "command", "text", "model"),
    [
        ("＆ask 你好", "問", "你好", None),
        ("&newchat", "新對話", "", None),
        ("&新對話", "新對話", "", None),
        ("&無痕", "無痕", "", None),
        ("&說明", "說明", "", None),
        ("&help 我寫信", "問", "help 我寫信", None),  # D18：英文名稱不是前綴別名
        ("&今天天氣如何", "問", "今天天氣如何", None),  # D14
        ("&q -m deepseek 全形　空白", "問", "全形　空白", "deepseek"),
    ],
)
async def test_commands_and_options(
    content: str, command: str, text: str, model: str | None
) -> None:
    inbound = await _convert(FakeMessage(content, guild=_guild()))
    assert (inbound.command, inbound.text, inbound.model) == (command, text, model)


async def test_guild_message_without_prefix_is_ignored() -> None:
    assert await _convert(FakeMessage("大家好", guild=_guild())) is None


async def test_dm_without_prefix_is_ask() -> None:
    inbound = await _convert(FakeMessage("  你好\n世界"))
    assert inbound.command == "問"
    assert inbound.text == "  你好\n世界"
    assert inbound.scope.guild_id is None


async def test_bot_messages_are_ignored() -> None:
    assert await _convert(FakeMessage("&問 hi", guild=_guild(), author=_user(bot=True))) is None
    assert await _convert(FakeMessage("hi", author=_user(bot=True))) is None


async def test_paste_is_appended_after_typed_text() -> None:
    paste = FakeAttachment("message.txt", "很長的內容\n  第二行".encode())
    other = FakeAttachment("a.png", b"png", content_type="image/png", id=901)
    inbound = await _convert(
        FakeMessage("&問 幫我摘要", guild=_guild(), attachments=[paste, other])
    )
    assert inbound.text == "幫我摘要\n很長的內容\n  第二行"
    assert [a.filename for a in inbound.attachments] == ["a.png"]


async def test_prefix_inside_pasted_text_is_recognized() -> None:
    paste = FakeAttachment("message.txt", "&問 這整段都是貼上的".encode())
    inbound = await _convert(FakeMessage("", guild=_guild(), attachments=[paste]))
    assert inbound.command == "問"
    assert inbound.text == "這整段都是貼上的"
    assert inbound.attachments == ()


async def test_paste_without_prefix() -> None:
    paste = FakeAttachment("message.txt", "只是貼一大段文字".encode())
    assert await _convert(FakeMessage("", guild=_guild(), attachments=[paste])) is None
    inbound = await _convert(FakeMessage("", attachments=[paste]))
    assert (inbound.command, inbound.text) == ("問", "只是貼一大段文字")


async def test_oversized_or_non_text_message_txt_stays_attachment() -> None:
    big = FakeAttachment("message.txt", b"", size=MAX_PASTE_BYTES + 1)
    binary = FakeAttachment("message.txt", b"x", content_type="application/octet-stream", id=902)
    inbound = await _convert(FakeMessage("&問 看附件", guild=_guild(), attachments=[big, binary]))
    assert inbound.text == "看附件"
    assert inbound.attachments == (
        AttachmentRef(id=900, filename="message.txt", size=MAX_PASTE_BYTES + 1,
                      url=big.url, content_type=big.content_type),
        AttachmentRef(id=902, filename="message.txt", size=1,
                      url=binary.url, content_type="application/octet-stream"),
    )  # fmt: skip


async def test_reply_and_thread_scope() -> None:
    thread = MagicMock(spec=discord.Thread, id=55, parent_id=20)
    reference = MagicMock(spec=discord.MessageReference, channel_id=55, message_id=99)
    inbound = await _convert(
        FakeMessage("&問 接著說", guild=_guild(), channel=thread, reference=reference)
    )
    assert inbound.scope == Scope(channel_id=20, guild_id=30, thread_id=55)
    assert inbound.reply_to == MessageRef(channel_id=55, message_id=99)


async def test_member_roles_exclude_everyone() -> None:
    everyone = MagicMock(spec=discord.Role, id=30)
    everyone.is_default.return_value = True
    mod = MagicMock(spec=discord.Role, id=31)
    mod.is_default.return_value = False
    member = MagicMock(spec=discord.Member, id=7, display_name="小明", roles=[everyone, mod])
    member.bot = False
    inbound = await _convert(FakeMessage("&問 hi", guild=_guild(), author=member))
    assert inbound.user.role_ids == (31,)


async def test_unrelated_guild_paste_is_not_downloaded() -> None:
    paste = FakeAttachment("message.txt", "&問 不會被讀".encode())
    message = FakeMessage("大家看這篇", guild=_guild(), attachments=[paste])
    assert await _convert(message) is None
    assert paste.reads == 0


@pytest.mark.parametrize(
    "error",
    [
        discord.NotFound(MagicMock(status=404, reason="Not Found"), "Unknown Attachment"),
        aiohttp.ServerDisconnectedError(),
    ],
)
async def test_failed_paste_read_keeps_attachment(error: Exception) -> None:
    paste = FakeAttachment("message.txt", b"", size=10, fail=error)
    inbound = await _convert(FakeMessage("&問 看看", guild=_guild(), attachments=[paste]))
    assert inbound.text == "看看"
    assert [a.filename for a in inbound.attachments] == ["message.txt"]


async def test_guild_custom_prefixes() -> None:
    """伺服器自訂前綴（D10）：只認這個伺服器的前綴；不保留 `&` 時 `&問` 不觸發。"""
    custom = await to_inbound(
        FakeMessage("ＭｅｔａＡＩ 翻譯 hello", guild=_guild()),  # type: ignore[arg-type]
        ("metaai",),
    )
    assert custom is not None and custom.command == "問" and custom.text == "翻譯 hello"
    dropped = FakeMessage("&問 你好", guild=_guild())
    assert await to_inbound(dropped, ("metaai",)) is None  # type: ignore[arg-type]
    kept = await to_inbound(FakeMessage("&問 你好", guild=_guild()), ("&", "metaai"))  # type: ignore[arg-type]
    assert kept is not None and kept.text == "你好"
