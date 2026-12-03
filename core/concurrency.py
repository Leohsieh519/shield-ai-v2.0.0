"""Concurrency control — per-user queue + global semaphore."""

import asyncio
import logging
import time

logger = logging.getLogger(__name__)

MAX_CONCURRENT = 5
LOCK_CLEANUP_SECONDS = 300
CLEANUP_INTERVAL = 60

_user_locks: dict[int, tuple[asyncio.Lock, float]] = {}
_sem = asyncio.Semaphore(MAX_CONCURRENT)
_last_cleanup = time.monotonic()


async def with_concurrency(uid: int, fn, *a, **kw):
    """Run *fn* under per-user queue + global concurrency limit."""
    _cleanup_if_needed()

    if uid not in _user_locks or _user_locks[uid][0].locked():
        lock = asyncio.Lock()
        _user_locks[uid] = (lock, time.monotonic())
    else:
        lock, _ = _user_locks[uid]

    _user_locks[uid] = (lock, time.monotonic())

    async with lock:
        _user_locks[uid] = (lock, time.monotonic())
        async with _sem:
            return await fn(*a, **kw)


def _cleanup_if_needed() -> None:
    """Remove locks that haven't been touched in LOCK_CLEANUP_SECONDS."""
    global _last_cleanup
    now = time.monotonic()
    if now - _last_cleanup < CLEANUP_INTERVAL:
        return
    _last_cleanup = now
    stale = [uid for uid, (_, ts) in _user_locks.items() if now - ts > LOCK_CLEANUP_SECONDS]
    for uid in stale:
        lock, _ = _user_locks[uid]
        if not lock.locked():
            del _user_locks[uid]
    if stale:
        logger.debug("Cleaned %d stale concurrency locks", len(stale))
