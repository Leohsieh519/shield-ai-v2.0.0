"""長期記憶的存取：新增、刪除、FTS5 檢索（10 §5.2、§9）。

目前只有使用者本人的記憶（`owner_type='user'`）；群組、助理記憶是 P4。
每個查詢都帶 `owner_id` 與可見範圍：A 的記憶不會出現在 B 的結果裡。

`memories_fts` 用 trigram tokenizer，`MATCH` 只查得到**三個字以上**的詞；
兩個字的詞（例如「台中」）改用 `LIKE`（10 §5.2）。`LIKE` 直接查 `memories`、
先用 owner 的索引篩過，只會掃這位使用者自己的記憶（上限 200 條）。
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    ColumnElement,
    Integer,
    and_,
    case,
    delete,
    func,
    literal,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from shield_ai.storage.models import Memory, MemoryEvent

MAX_FACTS = 200
"""每位使用者的事實記憶上限（10 §8；另外 50 筆回顧是 P3）。約 75 KB / 人（10 §9）。"""

ANYWHERE = "anywhere"
DM_ONLY = "dm_only"
USER = "user"
SYSTEM = "system"
EXTRACTED = "extracted"
ACTIVE = "active"
PENDING = "pending"
"""推測的記憶，等使用者在 `/記憶` 確認（#221）：不帶入 context，`recall` 查不到。"""
SUPERSEDED = "superseded"
MAX_PENDING = 20
"""每位使用者最多幾條待確認：推測的不能擠掉直接說的（仍算進 `MAX_FACTS`）。"""
SUPERSEDED_DAYS = 30
"""被新的取代的記憶保留幾天，讓「復原」找得回來（10 §4.2）。"""
MAX_PINNED = 5
"""每位使用者最多釘選幾條（#734）：每次回答都帶入，太多會擠掉和問題相關的。"""


class MemoryFull(Exception):
    """已達 `MAX_FACTS`（待確認的是 `MAX_PENDING`，釘選的是 `MAX_PINNED`）。"""


@dataclass(frozen=True, slots=True)
class StoredMemory:
    id: int
    content: str
    category: str
    visibility: str
    importance: float
    use_count: int
    last_used_at: datetime | None
    created_at: datetime
    pinned: bool = False
    expires_at: datetime | None = None
    """有時效的記憶：到這個時間就不再使用（10 §4.4）。"""


def _stored(m: Memory) -> StoredMemory:
    return StoredMemory(
        m.id,
        m.content,
        m.category,
        m.visibility,
        m.importance,
        m.use_count,
        m.last_used_at,
        m.created_at,
        m.pinned,
        m.expires_at,
    )


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _match(terms: Sequence[str]) -> str:
    """FTS5 查詢字串：每個詞當成片語（雙引號跳脫），用 OR 連接。"""
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)


def _hits(
    content: ColumnElement[str] | InstrumentedAttribute[str], terms: Sequence[str]
) -> ColumnElement[int]:
    """`content` 含有幾個詞：排序用，只碰到一個常見詞的不能擠掉最相關的（#432）。"""
    hits: ColumnElement[int] = literal(0)
    for t in terms:
        hits = hits + case((content.like(_like(t), escape="\\"), 1), else_=0)
    return hits


class MemoryStore:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        max_facts: int = MAX_FACTS,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._max_facts = max_facts
        self._clock = clock

    def _visible(
        self, user_id: int, visibilities: Sequence[str], status: str = ACTIVE
    ) -> ColumnElement[bool]:
        """本人的、使用中（或指定狀態）的、還沒過期、這個地方看得到的記憶。"""
        return and_(
            Memory.owner_type == USER,
            Memory.owner_id == user_id,
            Memory.status == status,
            Memory.visibility.in_(visibilities),
            or_(Memory.expires_at.is_(None), Memory.expires_at > self._clock()),
        )

    async def add(
        self,
        user_id: int,
        content: str,
        *,
        category: str,
        visibility: str,
        importance: float = 0.5,
        supersedes: int | None = None,
        source: str = "explicit",
        confidence: float = 1.0,
        status: str = ACTIVE,
        expires_at: datetime | None = None,
    ) -> int:
        """新增一條記憶：使用者明確要求記住的事（`explicit`），或自動擷取的（`extracted`）。

        `supersedes` 是被取代的舊記憶（例如「住台中」→「搬到台北」）：只能是本人的、
        還在使用中的記憶，標成 `superseded`（10 §4.2；保留 30 天供復原）。
        舊的有釘選時，新的接著釘選。
        `status=PENDING` 是推測的記憶（#221），等使用者確認；呼叫端不傳 `supersedes`。
        """
        now = self._clock()
        actor = SYSTEM if source == EXTRACTED else USER
        async with self._sessions.begin() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(Memory)
                .where(
                    Memory.owner_type == USER,
                    Memory.owner_id == user_id,
                    Memory.status.in_((ACTIVE, PENDING)),
                )
            )
            if status == PENDING:
                pending = await session.scalar(
                    select(func.count())
                    .select_from(Memory)
                    .where(
                        Memory.owner_type == USER,
                        Memory.owner_id == user_id,
                        Memory.status == PENDING,
                    )
                )
                if (pending or 0) >= MAX_PENDING:
                    raise MemoryFull
            replaced = None
            pinned = False
            if supersedes is not None:
                old = (
                    await session.execute(
                        update(Memory)
                        .where(
                            Memory.id == supersedes,
                            Memory.owner_type == USER,
                            Memory.owner_id == user_id,
                            Memory.status == ACTIVE,
                        )
                        .values(status=SUPERSEDED)
                        .returning(Memory.id, Memory.pinned)
                    )
                ).first()
                if old is not None:
                    replaced, pinned = old.id, old.pinned
            if replaced is None and (count or 0) >= self._max_facts:
                raise MemoryFull
            # 編號不重複使用：SQLite 會重用刪掉的最後一個編號，舊卡片上的「復原」「不要記」
            # 就會刪到之後才記住的另一件事。刪掉的記憶還留著事件，從事件也看得到用過的編號。
            # 和 INSERT 寫在同一句，同時新增兩條才不會拿到同一個編號
            used = select(Memory.id).union_all(select(MemoryEvent.memory_id)).subquery()
            next_id = select(func.coalesce(func.max(used.c.id), 0) + 1).scalar_subquery()
            memory = Memory(
                id=next_id,
                owner_type=USER,
                owner_id=user_id,
                category=category,
                content=content,
                visibility=visibility,
                source=source,
                confidence=confidence,
                importance=importance,
                status=status,
                supersedes_id=replaced,
                use_count=0,
                pinned=pinned,
                expires_at=expires_at,
                created_at=now,
            )
            session.add(memory)
            await session.flush()
            session.add(MemoryEvent(memory_id=memory.id, action="create", actor=actor, at=now))
            if replaced is not None:
                session.add(MemoryEvent(memory_id=replaced, action="update", actor=actor, at=now))
            return memory.id

    async def get(
        self, user_id: int, memory_id: int, *, visibilities: Sequence[str]
    ) -> StoredMemory | None:
        async with self._sessions() as session:
            memory = await session.scalar(
                select(Memory).where(Memory.id == memory_id, self._visible(user_id, visibilities))
            )
            return None if memory is None else _stored(memory)

    async def edit(
        self,
        user_id: int,
        memory_id: int,
        content: str,
        *,
        category: str,
        visibility: str,
        visibilities: Sequence[str],
    ) -> bool:
        """本人在 `/記憶` 修改（#734）：直接改原本那一條，日期換成現在，舊的內容不留。"""
        now = self._clock()
        async with self._sessions.begin() as session:
            edited = await session.scalar(
                update(Memory)
                .where(Memory.id == memory_id, self._visible(user_id, visibilities))
                .values(content=content, category=category, visibility=visibility, created_at=now)
                .returning(Memory.id)
            )
            if edited is None:
                return False
            session.add(MemoryEvent(memory_id=memory_id, action="update", actor=USER, at=now))
            return True

    async def pin(
        self, user_id: int, memory_id: int, pinned: bool, *, visibilities: Sequence[str]
    ) -> bool:
        """釘選或取消；看不到的記憶回傳 False，已經釘選 `MAX_PINNED` 條時拋出 `MemoryFull`。"""
        async with self._sessions.begin() as session:
            changed = await session.scalar(
                update(Memory)
                .where(Memory.id == memory_id, self._visible(user_id, visibilities))
                .values(pinned=pinned)
                .returning(Memory.id)
            )
            # 私訊限定的也算，所以不看 `visibilities`；超過時整筆交易復原
            count = await session.scalar(
                select(func.count())
                .select_from(Memory)
                .where(self._visible(user_id, (ANYWHERE, DM_ONLY)), Memory.pinned)
            )
            if pinned and (count or 0) > MAX_PINNED:
                raise MemoryFull
            return changed is not None

    async def pinned(self, user_id: int, *, visibilities: Sequence[str]) -> list[StoredMemory]:
        """釘選的記憶，每次回答都帶入。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Memory)
                .where(self._visible(user_id, visibilities), Memory.pinned)
                .order_by(Memory.id.desc())
            )
            return [_stored(m) for m in rows]

    async def delete(self, user_id: int, memory_id: int, *, visibilities: Sequence[str]) -> bool:
        """真的刪除（10 §6.2），不只是隱藏。看不到的記憶（例如公開頻道裡的 `dm_only`）不能刪。"""
        async with self._sessions.begin() as session:
            deleted = await session.scalar(
                delete(Memory)
                .where(Memory.id == memory_id, self._visible(user_id, visibilities))
                .returning(Memory.id)
            )
            if deleted is None:
                return False
            session.add(
                MemoryEvent(memory_id=memory_id, action="delete", actor=USER, at=self._clock())
            )
            return True

    async def undo(self, user_id: int, memory_ids: Sequence[int]) -> int:
        """回答卡的「復原」：刪掉本人剛記住的記憶，被它取代的舊記憶恢復成使用中（10 §4.2）。

        事件記成 `reject`（10 §8.1 的「不要記 / 復原率」）。回傳實際復原的條數。
        """
        now = self._clock()
        undone = 0
        async with self._sessions.begin() as session:
            for memory_id in memory_ids:
                row = (
                    await session.execute(
                        delete(Memory)
                        .where(Memory.id == memory_id, Memory.owner_type == USER)
                        .where(Memory.owner_id == user_id, Memory.status == ACTIVE)
                        .returning(Memory.supersedes_id)
                    )
                ).first()
                if row is None:
                    # 已經復原或刪掉了，或不是本人的記憶
                    continue
                if row.supersedes_id is not None:
                    await session.execute(
                        update(Memory)
                        .where(Memory.id == row.supersedes_id, Memory.status == SUPERSEDED)
                        .values(status=ACTIVE)
                    )
                session.add(MemoryEvent(memory_id=memory_id, action="reject", actor=USER, at=now))
                undone += 1
        return undone

    async def pending(
        self, user_id: int, *, visibilities: Sequence[str], offset: int = 0, limit: int
    ) -> tuple[list[StoredMemory], int]:
        """待確認的記憶（新的在前）與總條數：`/記憶` 的待確認區，擷取時也用來避免重複。"""
        where = self._visible(user_id, visibilities, PENDING)
        async with self._sessions() as session:
            total = await session.scalar(select(func.count()).select_from(Memory).where(where))
            rows = await session.scalars(
                select(Memory).where(where).order_by(Memory.id.desc()).offset(offset).limit(limit)
            )
            return [_stored(m) for m in rows], total or 0

    async def confirm(self, user_id: int, memory_id: int, *, visibilities: Sequence[str]) -> bool:
        """使用者確認推測的記憶：改成使用中，事件記成 `confirm`（10 §8.1 的待確認拒絕率）。"""
        async with self._sessions.begin() as session:
            confirmed = await session.scalar(
                update(Memory)
                .where(Memory.id == memory_id, self._visible(user_id, visibilities, PENDING))
                .values(status=ACTIVE)
                .returning(Memory.id)
            )
            if confirmed is None:
                return False
            session.add(
                MemoryEvent(memory_id=memory_id, action="confirm", actor=USER, at=self._clock())
            )
            return True

    async def dismiss(self, user_id: int, memory_id: int, *, visibilities: Sequence[str]) -> bool:
        """使用者說推測的記憶不對：真的刪除，事件記成 `dismiss`（和「不要記」的 `reject` 分開）。"""
        async with self._sessions.begin() as session:
            dismissed = await session.scalar(
                delete(Memory)
                .where(Memory.id == memory_id, self._visible(user_id, visibilities, PENDING))
                .returning(Memory.id)
            )
            if dismissed is None:
                return False
            session.add(
                MemoryEvent(memory_id=memory_id, action="dismiss", actor=USER, at=self._clock())
            )
            return True

    async def search(
        self, user_id: int, terms: Sequence[str], *, visibilities: Sequence[str], limit: int
    ) -> list[StoredMemory]:
        """含有任一個詞的記憶，符合越多詞的越前面，一樣多時新的在前。
        三個字以上用 FTS5 `MATCH`，更短的用 `LIKE`。"""
        long = [t for t in terms if len(t) >= 3]
        short = [t for t in terms if len(t) < 3]
        conditions = [Memory.content.like(_like(t), escape="\\") for t in short]
        if long:
            fts = (
                text("SELECT rowid FROM memories_fts WHERE memories_fts MATCH :q")
                .bindparams(q=_match(long))
                .columns(rowid=Integer)
            )
            conditions.append(Memory.id.in_(fts))
        if not conditions:
            return []
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Memory)
                .where(self._visible(user_id, visibilities), or_(*conditions))
                .order_by(_hits(Memory.content, terms).desc(), Memory.id.desc())
                .limit(limit)
            )
            return [_stored(m) for m in rows]

    async def recent(
        self,
        user_id: int,
        *,
        visibilities: Sequence[str],
        limit: int,
        category: str | None = None,
        temporary: bool | None = None,
    ) -> list[StoredMemory]:
        """最近用過或新增的記憶（10 §5.2 的「最近使用過的」候選）；`category` 只取那一類，
        `temporary` 只取有時效的（True）或長期的（False）。"""
        where = [self._visible(user_id, visibilities)]
        if category is not None:
            where.append(Memory.category == category)
        if temporary is not None:
            where.append(Memory.expires_at.is_not(None) == temporary)
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Memory)
                .where(*where)
                .order_by(func.coalesce(Memory.last_used_at, Memory.created_at).desc())
                .limit(limit)
            )
            return [_stored(m) for m in rows]

    async def page(
        self, user_id: int, *, visibilities: Sequence[str], offset: int, limit: int
    ) -> tuple[list[StoredMemory], int]:
        """`/記憶` 面板的一頁（釘選的在前，再來是新的）與總條數。"""
        async with self._sessions() as session:
            total = await session.scalar(
                select(func.count()).select_from(Memory).where(self._visible(user_id, visibilities))
            )
            rows = await session.scalars(
                select(Memory)
                .where(self._visible(user_id, visibilities))
                .order_by(Memory.pinned.desc(), Memory.id.desc())
                .offset(offset)
                .limit(limit)
            )
            return [_stored(m) for m in rows], total or 0

    async def mark_used(self, ids: Sequence[int]) -> None:
        """帶入 context 時更新使用次數（10 §8.1 的指標）。

        不另外寫 `use` 事件：每回合最多 5 筆，量太大；平均使用次數看 `use_count` 就夠了。
        """
        if not ids:
            return
        async with self._sessions.begin() as session:
            await session.execute(
                update(Memory)
                .where(Memory.id.in_(ids))
                .values(use_count=Memory.use_count + 1, last_used_at=self._clock())
            )

    async def purge(self) -> int:
        """每日清理：刪掉過期的，以及被取代超過 `SUPERSEDED_DAYS` 天的（10 §4.2、§4.4）。"""
        now = self._clock()
        replaced = (
            select(MemoryEvent.memory_id)
            .where(MemoryEvent.action == "update")
            .group_by(MemoryEvent.memory_id)
            .having(func.max(MemoryEvent.at) <= now - timedelta(days=SUPERSEDED_DAYS))
        )
        async with self._sessions.begin() as session:
            deleted = (
                await session.scalars(
                    delete(Memory)
                    .where(
                        or_(
                            Memory.expires_at <= now,
                            and_(Memory.status == SUPERSEDED, Memory.id.in_(replaced)),
                        )
                    )
                    .returning(Memory.id)
                )
            ).all()
            session.add_all(
                MemoryEvent(memory_id=i, action="delete", actor=SYSTEM, at=now) for i in deleted
            )
            return len(deleted)
