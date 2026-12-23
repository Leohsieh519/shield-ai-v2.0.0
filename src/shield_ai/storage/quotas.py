"""`quotas` 的 repository（02 §3.4）：配額的覆寫值。

只負責讀寫；預設值與判斷在 `control/quotas.py`。寫入和稽核在同一個交易裡（`add_audit`），
一起成功、一起失敗（02 §2）；沒有實際變更時不寫。
"""

from datetime import datetime

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shield_ai.storage.audit import Change, add_audit
from shield_ai.storage.models import Quota


class QuotaRepo:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def values(
        self, keys: list[str], targets: list[tuple[str, int]]
    ) -> dict[tuple[str, int, str], float]:
        """`targets` 是 `(scope, scope_id)`；有設定的才會出現在結果裡。"""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Quota).where(
                    Quota.key.in_(keys), tuple_(Quota.scope, Quota.scope_id).in_(targets)
                )
            )
            return {(r.scope, r.scope_id, r.key): r.value for r in rows}

    async def overrides(self) -> dict[tuple[str, int, str], float]:
        """所有覆寫（`/admin` 方案與額度頁列出用）；key 是 `(scope, scope_id, key)`。"""
        async with self._sessions() as session:
            rows = await session.scalars(select(Quota))
            return {(r.scope, r.scope_id, r.key): r.value for r in rows}

    async def set(
        self,
        scope: str,
        scope_id: int,
        key: str,
        value: float | None,
        *,
        change: Change,
        now: datetime,
    ) -> None:
        """`value` 是 None 時刪除覆寫（改回沿用預設）。"""
        async with self._sessions.begin() as session:
            row = await session.get(Quota, (scope, scope_id, key))
            old = None if row is None else row.value
            if old == value:
                return
            if value is None:
                await session.delete(row)
            else:
                await session.merge(Quota(scope=scope, scope_id=scope_id, key=key, value=value))
            add_audit(session, change, old, value, now)
