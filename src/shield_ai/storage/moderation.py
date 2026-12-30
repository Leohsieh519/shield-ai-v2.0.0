"""`moderation_events` 的 repository（02 §4.4、#138）。

原文片段用 `MASTER_KEY` 加密（`storage.types.seal`），清空片段不刪事件：
審查紀錄是防濫用的安全紀錄，刪掉等於累犯歸零（#138 的決定）。

自動冷卻與人工處置（警告、冷卻、封鎖）都和事件狀態、稽核在同一個交易裡（`add_audit`，同
`AccessRepo`）：一個對象在 `blacklist` 只有一列，不走自己開交易的 `AccessRepo.add_block`。
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import ColumnElement, Select, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import defer

from shield_ai.storage.access import Block
from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.blocked_images import BlockedImages
from shield_ai.storage.models import AuditLog, Blacklist, ModerationEvent
from shield_ai.storage.types import seal, unseal

log = structlog.get_logger(__name__)

VIEW_IMAGE = "moderation.view_image"
SYSTEM_ACTOR = 0
"""系統自動處置的稽核 `actor_id`（#138 的決定）。"""


@dataclass(frozen=True, slots=True)
class NewModerationEvent:
    user_id: int
    guild_id: int | None
    channel_id: int
    session_id: str | None
    target: str
    verdict: str
    categories: list[str]
    provider: str
    content_hash: str
    excerpt: str | None
    """原文片段（明文）；寫入時加密。"""
    status: str
    created_at: datetime
    image: tuple[str, bytes] | None = None
    """要保存給審核的人看的圖片 `(MIME, 內容)`（#691）。"""


@dataclass(frozen=True, slots=True)
class Strike:
    """算累犯次數需要的欄位（不含片段與雜湊）。"""

    id: int
    target: str
    verdict: str
    status: str
    categories: list[str]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class QueuedEvent:
    """`/admin` 審查頁顯示的事件：不含原文片段與雜湊（列表不解密）。"""

    id: int
    user_id: int
    guild_id: int | None
    channel_id: int
    target: str
    verdict: str
    categories: list[str]
    provider: str
    status: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Cleared:
    """標成誤判的結果（#598）。"""

    excerpt: str | None
    """解密的片段；已經清空時是 `None`。"""
    lifted: bool
    """一起解除了系統自動加的冷卻。"""
    blocked: bool
    """這個人現在還在黑名單上（人工處置，或扣掉這筆仍然達到門檻）。"""
    released: bool = False
    """同一張圖片會放行：有人看過圖片內容（#691）。"""


def _queued() -> Select[ModerationEvent]:
    """列表與詳情不讀（也不解密）片段與雜湊。"""
    return select(ModerationEvent).options(
        defer(ModerationEvent.excerpt), defer(ModerationEvent.content_hash)
    )


def _event(row: ModerationEvent) -> QueuedEvent:
    return QueuedEvent(
        row.id,
        row.user_id,
        row.guild_id,
        row.channel_id,
        row.target,
        row.verdict,
        row.categories,
        row.provider,
        row.status,
        row.created_at,
    )


class ModerationRepo:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        master_key: bytes,
        images: BlockedImages | None = None,
    ) -> None:
        """`images` 是 None 時不保存被擋的圖片（測試用）。"""
        self._sessions = sessions
        self._key = master_key
        self._images = images

    async def add(self, event: NewModerationEvent) -> int:
        excerpt = None if event.excerpt is None else seal(self._key, event.excerpt)
        row = ModerationEvent(
            user_id=event.user_id,
            guild_id=event.guild_id,
            channel_id=event.channel_id,
            session_id=event.session_id,
            target=event.target,
            verdict=event.verdict,
            categories=event.categories,
            provider=event.provider,
            content_hash=event.content_hash,
            excerpt=excerpt,
            status=event.status,
            created_at=event.created_at,
        )
        async with self._sessions.begin() as session:
            session.add(row)
        if event.image is not None and self._images is not None:
            try:
                await self._images.save(row.id, event.user_id, *event.image)
            except OSError as exc:  # 磁碟滿了等：事件照樣進佇列，只是看不到圖
                log.error("moderation_image_save_failed", error=type(exc).__name__)
        return row.id

    async def recent(self, user_id: int, *, since: datetime) -> list[Strike]:
        """這個人 `since` 之後的事件，舊的在前；哪些算次數由 `control.moderation` 判斷。"""
        async with self._sessions() as session:
            return await _strikes(session, user_id, since)

    async def cleared(self, user_id: int, content_hash: str, *, since: datetime) -> bool:
        """這個人的這段輸入，`since` 之後有沒有被標成誤判（#598）；只比雜湊，不解密。"""
        same = _cleared(user_id, content_hash, since)
        async with self._sessions() as session:
            found = await session.scalar(
                same.where(ModerationEvent.target.in_(("input", "link"))).limit(1)
            )
        return found is not None

    async def image_cleared(self, user_id: int, content_hash: str, *, since: datetime) -> bool:
        """同一張圖片有沒有被看過內容的人標成誤判（#691）；沒有人看過的不放行。"""
        same = _cleared(user_id, content_hash, since)
        async with self._sessions() as session:
            events = await session.scalars(same.where(ModerationEvent.target == "image"))
            for event_id in events.all():
                if await _image_seen(session, event_id):
                    return True
        return False

    def has_image(self, event_id: int) -> bool:
        return self._images is not None and self._images.has(event_id)

    async def view_image(
        self, event_id: int, *, change: Change, now: datetime
    ) -> tuple[str, bytes] | None:
        """解密被擋的圖片給 Developer 看；寫不進稽核就不給看。沒有保存或已經刪除時回傳 None。"""
        image = None if self._images is None else await self._images.load(event_id)
        if image is not None:
            async with self._sessions.begin() as session:
                add_audit(session, change, None, None, now)
        return image

    def purge_images(self) -> None:
        if self._images is not None:
            self._images.purge()

    def _drop_image(self, event_id: int) -> None:
        """事件處理完就不用再看圖片了。"""
        if self._images is not None:
            self._images.delete(event_id)

    async def viewed(self, event_id: int, actor_id: int, *, image: bool = False) -> bool:
        """`actor_id` 有沒有看過這筆的原文（看 `moderation.view` 稽核）；
        `image` 是有沒有看過圖片（`moderation.view_image`）。"""
        async with self._sessions() as session:
            found = await session.scalar(
                select(AuditLog.id)
                .where(
                    AuditLog.action == (VIEW_IMAGE if image else "moderation.view"),
                    AuditLog.target == f"moderation_event:{event_id}",
                    AuditLog.actor_id == actor_id,
                )
                .limit(1)
            )
        return found is not None

    async def events(
        self,
        *,
        statuses: Sequence[str] | None,
        user_id: int | None = None,
        offset: int = 0,
        limit: int,
    ) -> tuple[list[QueuedEvent], int]:
        """`/admin` 審查頁：符合條件的事件（新的在前，跳過 `offset` 筆、最多 `limit` 筆）與總數。

        `statuses` 是 None 時不限狀態；`user_id` 有值時只看這個人（#207）。
        """
        conditions: list[ColumnElement[bool]] = []
        if statuses is not None:
            conditions.append(ModerationEvent.status.in_(statuses))
        if user_id is not None:
            conditions.append(ModerationEvent.user_id == user_id)
        async with self._sessions() as session:
            rows = await session.scalars(
                _queued()
                .where(*conditions)
                .order_by(ModerationEvent.id.desc())
                .offset(offset)
                .limit(limit)
            )
            events = [_event(row) for row in rows]
            # 「全部」沒有條件，要明確指定資料表，不然 count 沒有 FROM
            total = await session.scalar(
                select(func.count()).select_from(ModerationEvent).where(*conditions)
            )
        return events, int(total or 0)

    async def pending_count(self) -> int:
        """待處理的事件數（`/admin` 總覽，#207）。"""
        async with self._sessions() as session:
            total = await session.scalar(
                select(func.count()).where(ModerationEvent.status == "pending")
            )
        return int(total or 0)

    async def same_content(self, event_id: int) -> int:
        """和這筆事件內容相同（`content_hash` 相同）的其他事件數；只比雜湊，不解密（#207）。"""
        digest = (
            select(ModerationEvent.content_hash)
            .where(ModerationEvent.id == event_id)
            .scalar_subquery()
        )
        async with self._sessions() as session:
            total = await session.scalar(
                select(func.count()).where(
                    ModerationEvent.content_hash == digest, ModerationEvent.id != event_id
                )
            )
        return int(total or 0)

    async def get(self, event_id: int) -> QueuedEvent | None:
        async with self._sessions() as session:
            row = await session.scalar(_queued().where(ModerationEvent.id == event_id))
            return None if row is None else _event(row)

    async def resolve(
        self, event_id: int, *, expected: str, status: str, change: Change, now: datetime
    ) -> bool:
        """把事件從 `expected` 改成 `status`（誤判 / 確認），和稽核在同一個交易裡。

        兩個人同時處理同一筆時，只有第一個會更新到；回傳 `False` 代表已經被處理了。
        """
        async with self._sessions.begin() as session:
            done = await _set_status(session, event_id, expected, status, change, now) is not None
        if done:
            self._drop_image(event_id)
        return done

    async def false_positive(
        self,
        event_id: int,
        *,
        actor_id: int,
        since: datetime,
        still_due: Callable[[Sequence[Strike]], bool],
        now: datetime,
    ) -> Cleared | None:
        """標成誤判；現在的冷卻是系統加的、而且不再需要時一起解除，都在同一個交易裡（#598）。

        `still_due` 拿這個人 `since` 之後的事件（這筆已經是誤判），判斷還該不該冷卻。
        回傳 `None` 代表已經被處理了。
        """
        async with self._sessions.begin() as session:
            change = Change(actor_id, "moderation.resolve", f"moderation_event:{event_id}", None)
            user_id = await _set_status(session, event_id, "pending", "false_positive", change, now)
            if user_id is None:
                return None
            blob = await session.scalar(
                select(ModerationEvent.excerpt).where(ModerationEvent.id == event_id)
            )
            released = await _image_seen(session, event_id)
            row = await session.get(Blacklist, ("user", user_id))
            blocked = row is not None and (row.until is None or row.until > now)
            lifted = False
            if row is not None and blocked and row.added_by == SYSTEM_ACTOR:
                lifted = not still_due(await _strikes(session, user_id, since))
                if lifted:
                    old = Block("user", user_id, row.reason, row.until).as_json()
                    reason = f"審查事件 #{event_id} 標成誤判"
                    removed = Change(actor_id, "blacklist.remove", f"user:{user_id}", reason)
                    add_audit(session, removed, old, None, now)
                    await session.delete(row)
        excerpt = None if blob is None else unseal(self._key, blob)
        self._drop_image(event_id)
        return Cleared(excerpt, lifted, blocked and not lifted, released)

    async def warn(
        self, event_id: int, *, expected: str, delivered: bool, actor_id: int, now: datetime
    ) -> bool:
        """警告：事件標成 `confirmed`，稽核 `moderation.resolve` 與 `moderation.warn`
        （記有沒有私訊成功，`delivered`）在同一個交易裡。回傳 `False` 代表已經被處理了。
        """
        async with self._sessions.begin() as session:
            change = Change(actor_id, "moderation.resolve", f"moderation_event:{event_id}", None)
            user_id = await _set_status(session, event_id, expected, "confirmed", change, now)
            if user_id is None:
                return False
            warned = Change(actor_id, "moderation.warn", f"user:{user_id}", None)
            add_audit(session, warned, None, {"event": event_id, "delivered": delivered}, now)
        self._drop_image(event_id)
        return True

    async def sanction(
        self,
        event_id: int,
        *,
        expected: str,
        until: datetime | None,
        reason: str,
        actor_id: int,
        now: datetime,
    ) -> bool:
        """人工冷卻（`until` 有值）或永久封鎖（`until` 是 `None`）：事件標成 `confirmed`、
        寫 `blacklist`、兩筆稽核（`moderation.resolve`、`blacklist.add`）在同一個交易裡，
        一起成功、一起失敗。回傳 `False` 代表已經被處理了，什麼都沒寫。

        和自動冷卻不同，這裡會覆蓋既有的黑名單（包含永久封鎖）；要不要覆蓋由呼叫端先問過。
        """
        async with self._sessions.begin() as session:
            change = Change(actor_id, "moderation.resolve", f"moderation_event:{event_id}", reason)
            user_id = await _set_status(session, event_id, expected, "confirmed", change, now)
            if user_id is None:
                return False
            listed = f"審查事件 #{event_id}：{reason}"
            row = await session.get(Blacklist, ("user", user_id))
            old = None if row is None else Block("user", user_id, row.reason, row.until).as_json()
            await session.merge(
                Blacklist(
                    kind="user",
                    target_id=user_id,
                    reason=listed,
                    until=until,
                    added_by=actor_id,
                    added_at=now,
                )
            )
            added = Change(actor_id, "blacklist.add", f"user:{user_id}", listed)
            add_audit(session, added, old, Block("user", user_id, listed, until).as_json(), now)
        self._drop_image(event_id)
        return True

    async def view_excerpt(self, event_id: int, *, change: Change, now: datetime) -> str | None:
        """解密原文片段給 Developer 看，和 `moderation.view` 稽核在同一個交易裡：
        寫不進稽核就不給看。片段已清空（過期或使用者刪除資料）時回傳 `None`，不寫稽核。
        """
        async with self._sessions.begin() as session:
            blob = await session.scalar(
                select(ModerationEvent.excerpt).where(ModerationEvent.id == event_id)
            )
            if blob is None:
                return None
            text = unseal(self._key, blob)
            add_audit(session, change, None, None, now)
        return text

    async def cool_down(self, user_id: int, *, until: datetime, reason: str, now: datetime) -> bool:
        """自動冷卻：寫 `blacklist` 與稽核（`actor_id=0`）。回傳有沒有寫入。

        已經是永久封鎖、或現有的冷卻比較晚結束時不寫：一個對象只有一列，
        覆蓋會把永久封鎖或更長的冷卻縮短（#138 的決定）。
        """
        async with self._sessions.begin() as session:
            row = await session.get(Blacklist, ("user", user_id))
            if row is not None and (row.until is None or row.until >= until):
                return False
            old = None if row is None else Block("user", user_id, row.reason, row.until).as_json()
            await session.merge(
                Blacklist(
                    kind="user",
                    target_id=user_id,
                    reason=reason,
                    until=until,
                    added_by=SYSTEM_ACTOR,
                    added_at=now,
                )
            )
            change = Change(SYSTEM_ACTOR, "blacklist.add", f"user:{user_id}", reason)
            add_audit(session, change, old, Block("user", user_id, reason, until).as_json(), now)
        return True

    async def clear_excerpts(self, *, before: datetime) -> int:
        """清空 `before` 之前建立的事件的原文片段（每日清理工作）。回傳清了幾筆。"""
        return await self._clear(ModerationEvent.created_at < before)

    async def forget_user(self, user_id: int) -> int:
        """「刪除我的所有資料」（#135 呼叫）：只清這個人的原文片段與被擋的圖片，
        事件與黑名單保留。"""
        if self._images is not None:
            self._images.forget_user(user_id)
        return await self._clear(ModerationEvent.user_id == user_id)

    async def export_user(self, user_id: int) -> list[dict[str, Any]]:
        """「匯出我的所有資料」（#135 呼叫）：只有中繼資料，不含片段、雜湊、處理者。"""
        async with self._sessions() as session:
            rows = await session.execute(
                select(
                    ModerationEvent.created_at,
                    ModerationEvent.target,
                    ModerationEvent.categories,
                    ModerationEvent.status,
                )
                .where(ModerationEvent.user_id == user_id)
                .order_by(ModerationEvent.id)
            )
        return [
            {"created_at": at.isoformat(), "target": target, "categories": cats, "status": status}
            for at, target, cats, status in rows
        ]

    async def _clear(self, condition: Any) -> int:
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(ModerationEvent)
                .where(condition, ModerationEvent.excerpt.is_not(None))
                .values(excerpt=None)
            )
        return int(result.rowcount)  # type: ignore[attr-defined]


def _cleared(user_id: int, content_hash: str, since: datetime) -> Select[int]:
    return select(ModerationEvent.id).where(
        ModerationEvent.user_id == user_id,
        ModerationEvent.content_hash == content_hash,
        ModerationEvent.status == "false_positive",
        ModerationEvent.resolved_at > since,
    )


async def _image_seen(session: AsyncSession, event_id: int) -> bool:
    found = await session.scalar(
        select(AuditLog.id)
        .where(AuditLog.action == VIEW_IMAGE, AuditLog.target == f"moderation_event:{event_id}")
        .limit(1)
    )
    return found is not None


async def _strikes(session: AsyncSession, user_id: int, since: datetime) -> list[Strike]:
    rows = await session.execute(
        select(
            ModerationEvent.id,
            ModerationEvent.target,
            ModerationEvent.verdict,
            ModerationEvent.status,
            ModerationEvent.categories,
            ModerationEvent.created_at,
        )
        .where(ModerationEvent.user_id == user_id, ModerationEvent.created_at > since)
        .order_by(ModerationEvent.id)
    )
    return [Strike(*row) for row in rows]


async def _set_status(
    session: AsyncSession,
    event_id: int,
    expected: str,
    status: str,
    change: Change,
    now: datetime,
) -> int | None:
    """`UPDATE … WHERE id=? AND status=<expected>` 加一筆稽核；沒更新到（已經被別人處理）
    回傳 `None`，否則回傳事件的使用者。呼叫端的交易負責 commit。
    """
    result = await session.execute(
        update(ModerationEvent)
        .where(ModerationEvent.id == event_id, ModerationEvent.status == expected)
        .values(status=status, resolved_by=change.actor_id, resolved_at=now)
    )
    if not result.rowcount:  # type: ignore[attr-defined]
        return None
    add_audit(session, change, {"status": expected}, {"status": status}, now)
    return await session.scalar(
        select(ModerationEvent.user_id).where(ModerationEvent.id == event_id)
    )
