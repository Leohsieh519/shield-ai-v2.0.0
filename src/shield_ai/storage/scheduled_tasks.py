"""`scheduled_tasks` 的 repository（01 §5.10、#586）。"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.models import ScheduledTaskRow

ACTIVE = "active"
PAUSED = "paused"


@dataclass(frozen=True, slots=True)
class ScheduledTask:
    id: int
    user_id: int
    kind: str
    prompt: str
    rule: dict[str, Any]
    timezone: str
    next_run_at: datetime
    failures: int
    source: dict[str, Any] | None = None
    seen: str | None = None


@dataclass(frozen=True, slots=True)
class Renewal:
    id: int
    user_id: int
    prompt: str
    renew_by: datetime


@dataclass(frozen=True, slots=True)
class TaskInfo:
    """給本人看的任務。"""

    id: int
    kind: str
    prompt: str
    rule: dict[str, Any]
    timezone: str
    status: str
    pause_reason: str | None
    next_run_at: datetime | None
    """None 是一次性的任務正在做，或做到一半停下來。"""
    renew_by: datetime | None
    source: dict[str, Any] | None = None


class ScheduledTaskRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def add(
        self,
        user_id: int,
        kind: str,
        prompt: str,
        rule: dict[str, Any],
        timezone: str,
        next_run_at: datetime,
        now: datetime,
        renew_by: datetime | None = None,
        source: dict[str, Any] | None = None,
        seen: str | None = None,
    ) -> int:
        async with self._sessions.begin() as session:
            row = ScheduledTaskRow(
                user_id=user_id,
                kind=kind,
                prompt=prompt,
                rule_json=rule,
                timezone=timezone,
                status=ACTIVE,
                failures=0,
                next_run_at=next_run_at,
                renew_by=renew_by,
                source_json=source,
                seen_text=seen,
                created_at=now,
            )
            session.add(row)
            await session.flush()
            return row.id

    async def owned(self, user_id: int) -> Sequence[TaskInfo]:
        """這個人的任務，先建立的在前。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(ScheduledTaskRow)
                .where(ScheduledTaskRow.user_id == user_id)
                .order_by(ScheduledTaskRow.id)
            )
            return [
                TaskInfo(
                    r.id,
                    r.kind,
                    r.prompt,
                    r.rule_json,
                    r.timezone,
                    r.status,
                    r.pause_reason,
                    r.next_run_at,
                    r.renew_by,
                    r.source_json,
                )
                for r in rows
            ]

    async def count(self, user_id: int, kinds: Collection[str]) -> int:
        async with self._sessions() as session:
            found = await session.scalar(
                select(func.count())
                .select_from(ScheduledTaskRow)
                .where(ScheduledTaskRow.user_id == user_id, ScheduledTaskRow.kind.in_(kinds))
            )
            return found or 0

    async def delete(self, user_id: int, task_id: int) -> bool:
        """只刪得掉本人的。"""
        return await self._update(
            delete(ScheduledTaskRow).where(
                ScheduledTaskRow.id == task_id, ScheduledTaskRow.user_id == user_id
            )
        )

    async def ran_since(self, user_id: int, kind: str, since: datetime) -> int:
        """`since` 之後執行過的任務數。每個任務一天最多一次，所以就是次數；做完刪掉的一次性任務，
        和本人改了時間、同一天又做一次的不算（每次都是本人自己按的）。"""
        async with self._sessions() as session:
            found = await session.scalar(
                select(func.count())
                .select_from(ScheduledTaskRow)
                .where(
                    ScheduledTaskRow.user_id == user_id,
                    ScheduledTaskRow.kind == kind,
                    ScheduledTaskRow.last_run_at >= since,
                )
            )
            return found or 0

    async def due(self, kind: str, now: datetime) -> Sequence[ScheduledTask]:
        """到期的任務，先到期的在前。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(ScheduledTaskRow)
                .where(
                    ScheduledTaskRow.kind == kind,
                    ScheduledTaskRow.status == ACTIVE,
                    ScheduledTaskRow.next_run_at <= now,
                )
                .order_by(ScheduledTaskRow.next_run_at, ScheduledTaskRow.id)
            )
            return [
                ScheduledTask(
                    r.id,
                    r.user_id,
                    r.kind,
                    r.prompt,
                    r.rule_json,
                    r.timezone,
                    r.next_run_at,
                    r.failures,
                    r.source_json,
                    r.seen_text,
                )
                for r in rows
                if r.next_run_at is not None
            ]

    async def claim(self, task: ScheduledTask, next_run_at: datetime | None) -> bool:
        """開始做之前先換成下一次；讀出來之後被刪除、暫停或改過時間時回傳 False。

        一次性的沒有下一次，做的時候是 NULL，做完由 `finish` 刪掉。
        """
        return await self._update(
            update(ScheduledTaskRow)
            .where(
                ScheduledTaskRow.id == task.id,
                ScheduledTaskRow.status == ACTIVE,
                ScheduledTaskRow.next_run_at == task.next_run_at,
            )
            .values(next_run_at=next_run_at)
        )

    async def finish(self, task_id: int, now: datetime) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                delete(ScheduledTaskRow).where(
                    ScheduledTaskRow.id == task_id, ScheduledTaskRow.next_run_at.is_(None)
                )
            )
            await session.execute(
                update(ScheduledTaskRow)
                .where(ScheduledTaskRow.id == task_id)
                .values(last_run_at=now, failures=0)
            )

    async def seen(self, task_id: int, text: str) -> None:
        """監看：這次的內容已經處理過。"""
        await self._update(
            update(ScheduledTaskRow).where(ScheduledTaskRow.id == task_id).values(seen_text=text)
        )

    async def failed(self, task_id: int, now: datetime) -> None:
        """做了但沒有成功：等下一次，不重試。"""
        await self._update(
            update(ScheduledTaskRow)
            .where(ScheduledTaskRow.id == task_id)
            .values(last_run_at=now, failures=ScheduledTaskRow.failures + 1)
        )

    async def retry(self, task_id: int, at: datetime) -> None:
        await self._update(
            update(ScheduledTaskRow)
            .where(ScheduledTaskRow.id == task_id)
            .values(next_run_at=at, failures=ScheduledTaskRow.failures + 1)
        )

    async def postpone(self, task_id: int, at: datetime) -> None:
        """改到 `at` 再做，不算失敗。"""
        await self._update(
            update(ScheduledTaskRow).where(ScheduledTaskRow.id == task_id).values(next_run_at=at)
        )

    async def pause(self, task_id: int, reason: str) -> None:
        await self._update(
            update(ScheduledTaskRow)
            .where(ScheduledTaskRow.id == task_id)
            .values(status=PAUSED, pause_reason=reason)
        )

    async def pause_owned(self, user_id: int, task_id: int, reason: str) -> bool:
        """本人的、還沒暫停、而且不是正在做的一次性任務。"""
        return await self._update(
            update(ScheduledTaskRow)
            .where(
                ScheduledTaskRow.id == task_id,
                ScheduledTaskRow.user_id == user_id,
                ScheduledTaskRow.status == ACTIVE,
                ScheduledTaskRow.next_run_at.is_not(None),
            )
            .values(status=PAUSED, pause_reason=reason)
        )

    async def resume_owned(
        self, user_id: int, task_id: int, next_run_at: datetime, renew_by: datetime | None
    ) -> bool:
        """本人按了繼續：不管當初為什麼暫停。"""
        return await self._update(
            update(ScheduledTaskRow)
            .where(
                ScheduledTaskRow.id == task_id,
                ScheduledTaskRow.user_id == user_id,
                ScheduledTaskRow.status == PAUSED,
            )
            .values(
                status=ACTIVE,
                pause_reason=None,
                failures=0,
                next_run_at=next_run_at,
                renew_by=renew_by,
                renew_asked_at=None,
            )
        )

    async def edit_owned(
        self, user_id: int, task: TaskInfo, prompt: str, rule: dict[str, Any], next_run_at: datetime
    ) -> bool:
        """改內容與時間，狀態不變；讀出 `task` 之後剛好開始執行、暫停或刪除時回傳 False。"""
        return await self._update(
            update(ScheduledTaskRow)
            .where(
                ScheduledTaskRow.id == task.id,
                ScheduledTaskRow.user_id == user_id,
                ScheduledTaskRow.status == task.status,
                ScheduledTaskRow.next_run_at.is_not_distinct_from(task.next_run_at),
            )
            .values(prompt=prompt, rule_json=rule, next_run_at=next_run_at)
        )

    async def pause_interrupted(self, kind: str, reason: str) -> int:
        """上次做到一半就出錯或停機的一次性任務改成暫停，讓本人看得到。"""
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(ScheduledTaskRow)
                .where(
                    ScheduledTaskRow.kind == kind,
                    ScheduledTaskRow.status == ACTIVE,
                    ScheduledTaskRow.next_run_at.is_(None),
                )
                .values(status=PAUSED, pause_reason=reason)
            )
            assert isinstance(result, CursorResult)
            return result.rowcount

    async def to_renew(self, before: datetime) -> Sequence[Renewal]:
        """期限在 `before` 之前、這一期還沒問過的。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(ScheduledTaskRow)
                .where(
                    ScheduledTaskRow.status == ACTIVE,
                    ScheduledTaskRow.renew_asked_at.is_(None),
                    ScheduledTaskRow.renew_by <= before,
                )
                .order_by(ScheduledTaskRow.id)
            )
            return [
                Renewal(r.id, r.user_id, r.prompt, r.renew_by)
                for r in rows
                if r.renew_by is not None
            ]

    async def renewal_asked(self, task_id: int, now: datetime, renew_by: datetime) -> None:
        await self._update(
            update(ScheduledTaskRow)
            .where(ScheduledTaskRow.id == task_id)
            .values(renew_asked_at=now, renew_by=renew_by)
        )

    async def expire(self, now: datetime, reason: str) -> bool:
        """問過了、到期還沒續的改成暫停。"""
        return await self._update(
            update(ScheduledTaskRow)
            .where(
                ScheduledTaskRow.status == ACTIVE,
                ScheduledTaskRow.renew_asked_at.is_not(None),
                ScheduledTaskRow.renew_by <= now,
            )
            .values(status=PAUSED, pause_reason=reason)
        )

    async def renew(self, user_id: int, task_id: int, renew_by: datetime) -> bool:
        """只續得了本人的、需要續期的。"""
        return await self._update(
            update(ScheduledTaskRow)
            .where(
                ScheduledTaskRow.id == task_id,
                ScheduledTaskRow.user_id == user_id,
                ScheduledTaskRow.renew_by.is_not(None),
            )
            .values(renew_by=renew_by, renew_asked_at=None)
        )

    async def resume(self, task_id: int, reason: str, next_run_at: datetime) -> None:
        """因為 `reason` 暫停的恢復執行；其他原因暫停的不動。"""
        await self._update(
            update(ScheduledTaskRow)
            .where(
                ScheduledTaskRow.id == task_id,
                ScheduledTaskRow.status == PAUSED,
                ScheduledTaskRow.pause_reason == reason,
            )
            .values(status=ACTIVE, pause_reason=None, failures=0, next_run_at=next_run_at)
        )

    async def _update(self, statement: Any) -> bool:
        async with self._sessions.begin() as session:
            result = await session.execute(statement)
            assert isinstance(result, CursorResult)
            return result.rowcount > 0
