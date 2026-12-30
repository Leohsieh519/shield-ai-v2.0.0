"""被審查擋下的圖片，給審核的人看（02 §4.4、#691）。

- 每張圖用 `MASTER_KEY` 加密存成一個檔案，不放進 DB：DB 有大小預算，也會進每日備份。
- 事件處理完就刪；沒處理的最多留 `KEEP`，全部加起來超過 `MAX_TOTAL_BYTES` 時先刪最舊的。
- `minors` 的圖片不會送到這裡（`control.moderation`）。
"""

import asyncio
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEEP = timedelta(days=7)
MAX_TOTAL_BYTES = 30 * 1024 * 1024
"""主機的磁碟很小（09 §4）；一張圖最多 5 MB。"""
_NONCE_BYTES = 12


class BlockedImages:
    def __init__(
        self,
        folder: Path,
        *,
        master_key: bytes,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._folder = folder
        self._cipher = AESGCM(master_key)
        self._clock = clock

    async def save(self, event_id: int, user_id: int, media_type: str, data: bytes) -> None:
        await asyncio.to_thread(self._save, event_id, user_id, media_type, data)

    async def load(self, event_id: int) -> tuple[str, bytes] | None:
        """`(MIME, 圖片)`；沒有保存、已經刪除或過期時是 None。"""
        return await asyncio.to_thread(self._load, event_id)

    def has(self, event_id: int) -> bool:
        return any(not self._expired(path) for path in self._folder.glob(f"{event_id}-*"))

    def delete(self, event_id: int) -> None:
        self._delete(f"{event_id}-*")

    def forget_user(self, user_id: int) -> None:
        self._delete(f"*-{user_id}")

    def purge(self) -> None:
        """刪掉過期的；剩下的超過總量時從最舊的開始刪。"""
        left = 0
        for path in sorted(self._folder.glob("*-*"), key=self._saved_at, reverse=True):
            left += path.stat().st_size
            if left > MAX_TOTAL_BYTES or self._expired(path):
                path.unlink(missing_ok=True)

    def _save(self, event_id: int, user_id: int, media_type: str, data: bytes) -> None:
        self._folder.mkdir(parents=True, exist_ok=True)
        path = self._folder / f"{event_id}-{user_id}"
        nonce = os.urandom(_NONCE_BYTES)
        # 檔名一起驗證：檔案被改名（換成別的事件）時解不開
        sealed = self._cipher.encrypt(nonce, media_type.encode() + b"\n" + data, path.name.encode())
        path.write_bytes(nonce + sealed)
        now = self._clock().timestamp()
        os.utime(path, (now, now))
        self.purge()

    def _load(self, event_id: int) -> tuple[str, bytes] | None:
        for path in self._folder.glob(f"{event_id}-*"):
            if self._expired(path):
                continue
            blob = path.read_bytes()
            nonce, sealed = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
            plain = self._cipher.decrypt(nonce, sealed, path.name.encode())
            media_type, _, data = plain.partition(b"\n")
            return media_type.decode(), data
        return None

    def _delete(self, pattern: str) -> None:
        for path in self._folder.glob(pattern):
            path.unlink(missing_ok=True)

    def _saved_at(self, path: Path) -> float:
        return path.stat().st_mtime

    def _expired(self, path: Path) -> bool:
        return self._saved_at(path) <= (self._clock() - KEEP).timestamp()
