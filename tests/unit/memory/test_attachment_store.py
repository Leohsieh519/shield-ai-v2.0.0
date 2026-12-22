"""附件文字跟著對話保存（12 §3.1，#126）：連續編號、上限、CASCADE。"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.agent.inbound import Scope
from shield_ai.inputs.files import IMAGE_READY, InputFile, listing
from shield_ai.memory.session import ConversationMemory
from shield_ai.storage.conversations import ConversationRepo, StoredAttachment
from shield_ai.storage.models import Conversation, ConversationAttachment

CHANNEL = Scope(channel_id=10, guild_id=1)
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)


def _file(seq: int, text: str | None = "內容") -> StoredAttachment:
    return StoredAttachment(seq, f"{seq}.txt", "text", 10, text, media_type="text/csv")


async def _turn(memory: ConversationMemory, user: int, *files: StoredAttachment) -> None:
    loaded = await memory.load(user, CHANNEL)
    await memory.save_turn(loaded, "q", "a", None, files)


async def _count(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as session:
        return (await session.execute(select(func.count(ConversationAttachment.id)))).scalar_one()


async def test_numbering_continues_and_later_turns_read_back(
    conversation_repo: ConversationRepo,
) -> None:
    memory = ConversationMemory(conversation_repo, clock=lambda: NOW)
    assert await memory.next_attachment_seq(1, CHANNEL) == 1
    await _turn(memory, 1, _file(1), _file(2))
    assert await memory.next_attachment_seq(1, CHANNEL) == 3
    await _turn(memory, 1)  # 沒有附件的回合不影響編號
    assert await memory.next_attachment_seq(1, CHANNEL) == 3
    assert await memory.attachment(1, CHANNEL, 2) == _file(2)
    # 別人、別的地方讀不到
    assert await memory.attachment(2, CHANNEL, 2) is None
    assert await memory.attachment(1, Scope(channel_id=11), 2) is None


async def test_numbering_skips_images_listed_in_history(
    conversation_repo: ConversationRepo,
) -> None:
    memory = ConversationMemory(conversation_repo, clock=lambda: NOW)
    image = InputFile(1, "貓.png", "image", 2048, note=IMAGE_READY)
    question = f"這是什麼\n\n{listing((image,))}"
    await memory.save_turn(await memory.load(1, CHANNEL), question, "一隻貓", None)
    assert await memory.next_attachment_seq(1, CHANNEL) == 2
    await _turn(memory, 1, _file(2))
    assert await memory.next_attachment_seq(1, CHANNEL) == 3


async def test_new_conversation_starts_from_one(conversation_repo: ConversationRepo) -> None:
    now = [NOW]
    memory = ConversationMemory(conversation_repo, clock=lambda: now[0])
    await _turn(memory, 1, _file(1))
    now[0] += timedelta(hours=13)  # 閒置逾時
    assert await memory.next_attachment_seq(1, CHANNEL) == 1
    assert await memory.attachment(1, CHANNEL, 1) is None
    now[0] = NOW
    await memory.reset(1, CHANNEL)
    assert await memory.next_attachment_seq(1, CHANNEL) == 1


async def test_branch_does_not_copy_attachments(conversation_repo: ConversationRepo) -> None:
    memory = ConversationMemory(conversation_repo, clock=lambda: NOW)
    await _turn(memory, 1, _file(1))
    await memory.branch(2, CHANNEL, "q", "a")
    assert await memory.next_attachment_seq(2, CHANNEL) == 1
    assert await memory.attachment(2, CHANNEL, 1) is None


async def test_user_total_clears_oldest_text(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    repo = ConversationRepo(db_sessions, max_user_attachment_chars=5)
    memory = ConversationMemory(repo, clock=lambda: NOW)
    await _turn(memory, 1, _file(1, "一二"), _file(2, "三四"))
    await _turn(memory, 1, _file(3, "五六"))
    # 2 + 2 + 2 > 5：最舊的附件 1 清掉文字，列保留
    assert await memory.attachment(1, CHANNEL, 1) == _file(1, None)
    assert await memory.attachment(1, CHANNEL, 3) == _file(3, "五六")
    other = ConversationMemory(repo, clock=lambda: NOW)
    await _turn(other, 2, _file(1, "七八"))  # 每位使用者分開算
    assert await memory.attachment(1, CHANNEL, 2) == _file(2, "三四")


async def test_large_db_skips_attachments_but_keeps_turn(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    memory = ConversationMemory(ConversationRepo(db_sessions, max_db_bytes=0), clock=lambda: NOW)
    await _turn(memory, 1, _file(1))
    assert await _count(db_sessions) == 0
    assert (await memory.load(1, CHANNEL)).history  # 問答照常保存


async def test_deleting_conversation_cascades(
    db_sessions: async_sessionmaker[AsyncSession],
) -> None:
    # 「刪除我的所有資料」（#135）刪 conversations 就會一起刪掉附件
    memory = ConversationMemory(ConversationRepo(db_sessions), clock=lambda: NOW)
    await _turn(memory, 1, _file(1), _file(2))
    assert await _count(db_sessions) == 2
    async with db_sessions.begin() as session:
        await session.execute(delete(Conversation).where(Conversation.user_id == 1))
    assert await _count(db_sessions) == 0


async def test_duplicate_seq_keeps_first_and_saves_turn(
    conversation_repo: ConversationRepo,
) -> None:
    memory = ConversationMemory(conversation_repo, clock=lambda: NOW)
    await _turn(memory, 1, _file(1, "先"))
    await _turn(memory, 1, _file(1, "後"), _file(2))  # 同時跑的回合算到同一個編號
    assert await memory.attachment(1, CHANNEL, 1) == _file(1, "先")
    assert await memory.attachment(1, CHANNEL, 2) == _file(2)
    assert len((await memory.load(1, CHANNEL)).history) == 4
