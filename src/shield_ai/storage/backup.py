"""每日 DB 備份到 Cloudflare R2，以及還原（docs/09-deployment.md §4、DECISIONS H11）。

流程：在一個讀取交易裡用 `iterdump()` 串流匯出 SQL → zlib 壓縮 → 用 `BACKUP_KEY`
分框加密 → 分段上傳。**磁碟上不產生完整副本**（不用 online backup / `VACUUM INTO`），
記憶體裡最多只有一個上傳分段（8 MiB）。

加密格式（每一框各自用 AES-256-GCM）：

    檔頭  b"SHB1"
    每一框 [是否最後一框 1 byte][長度 4 bytes][nonce 12 bytes][密文 + 16 bytes tag]

每一框的 AAD 是「檔頭 + 框的序號 + 是否最後一框」，所以框被調換順序、刪掉、
或檔案被截斷（找不到最後一框）都會在還原時發現。
"""

import asyncio
import codecs
import os
import re
import sqlite3
import struct
import zlib
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from pathlib import Path
from typing import Protocol

import structlog
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

log = structlog.get_logger(__name__)

PREFIX = "backups/"
KEEP = 7
MAGIC = b"SHB1"
FRAME_BYTES = 1024 * 1024  # 每一框約 1 MiB 的壓縮資料
PART_BYTES = 8 * 1024 * 1024  # R2 分段上傳每段至少 5 MiB（最後一段除外）
_NONCE = 12
_HEADER = struct.Struct(">BI")
# `iterdump()` 對虛擬資料表（FTS5）不輸出 CREATE，而是直接寫入 sqlite_master
_VIRTUAL_TABLE = re.compile(
    r"INSERT INTO sqlite_master\(type,name,tbl_name,rootpage,sql\)VALUES\('table','(\w+)',"
)


class ObjectStore(Protocol):
    async def upload(self, key: str, parts: AsyncIterator[bytes]) -> None: ...
    async def list_keys(self, prefix: str) -> list[str]: ...
    async def delete(self, key: str) -> None: ...
    async def download(self, key: str) -> bytes: ...


class BackupError(Exception):
    pass


def _aad(index: int, final: bool) -> bytes:
    return MAGIC + struct.pack(">QB", index, final)


def _seal(aes: AESGCM, index: int, final: bool, data: bytes) -> bytes:
    nonce = os.urandom(_NONCE)
    sealed = nonce + aes.encrypt(nonce, data, _aad(index, final))
    return _HEADER.pack(final, len(sealed)) + sealed


def iter_backup(db_path: Path, key: bytes) -> Iterator[bytes]:
    """產生加密後的備份內容（一次一框）。同步函式，呼叫端放到 thread 執行。"""
    aes = AESGCM(key)
    compressor = zlib.compressobj(level=6)
    # check_same_thread=False：呼叫端用 asyncio.to_thread 逐框取用，每次可能在不同 thread
    conn = sqlite3.connect(db_path, check_same_thread=False)
    try:
        conn.execute("BEGIN")  # 讀取交易：整份匯出是同一個時間點的快照
        yield MAGIC
        index = 0
        pending = b""
        for statement in conn.iterdump():
            pending += compressor.compress(f"{statement}\n".encode())
            if len(pending) >= FRAME_BYTES:
                yield _seal(aes, index, False, pending)
                index += 1
                pending = b""
        yield _seal(aes, index, True, pending + compressor.flush())
    finally:
        conn.close()


def iter_restore(blob: bytes, key: bytes) -> Iterator[str]:
    """解密並解壓縮備份內容，產生 SQL 文字片段。"""
    if not blob.startswith(MAGIC):
        raise BackupError("不是輝盾 AI 的備份檔（檔頭不符）")
    aes = AESGCM(key)
    decompressor = zlib.decompressobj()
    # 一框的結尾可能切在一個中文字中間，剩下的位元組留到下一框
    decoder = codecs.getincrementaldecoder("utf-8")()
    pos, index = len(MAGIC), 0
    while pos < len(blob):
        final, length = _HEADER.unpack_from(blob, pos)
        pos += _HEADER.size
        frame = blob[pos : pos + length]
        pos += length
        # 金鑰錯誤或內容被竄改時 AESGCM 會丟出 InvalidTag
        data = aes.decrypt(frame[:_NONCE], frame[_NONCE:], _aad(index, bool(final)))
        yield decoder.decode(decompressor.decompress(data), final=bool(final))
        if final:
            if pos != len(blob):
                raise BackupError("備份檔在最後一框之後還有多餘的資料")
            return
        index += 1
    raise BackupError("備份檔不完整（找不到最後一框）")


def restore_to(blob: bytes, key: bytes, target: Path) -> None:
    """把備份還原成一個新的 SQLite 檔。目標檔案必須不存在。

    虛擬資料表（`memories_fts`、`episodes_fts`）的列略過不寫：它的定義直接寫進 sqlite_master，
    這條連線還看不到這張表；索引內容在影子資料表（`*_fts_data` 等）裡，已經跟著還原。
    """
    if target.exists():
        raise BackupError(f"{target} 已經存在，請指定新的檔案")
    conn = sqlite3.connect(target, isolation_level=None)
    try:
        # 和 storage/db.py 一樣：建表之前先設 auto_vacuum
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        buffer = ""
        virtual_rows: tuple[str, ...] = ()
        for chunk in iter_restore(blob, key):
            for line in chunk.splitlines(keepends=True):
                buffer += line
                if sqlite3.complete_statement(buffer):
                    if (table := _VIRTUAL_TABLE.match(buffer)) is not None:
                        virtual_rows += (f'INSERT INTO "{table[1]}" VALUES(',)
                    if not buffer.startswith(virtual_rows):
                        conn.execute(buffer)
                    buffer = ""
        if buffer.strip():
            raise BackupError("備份檔的 SQL 不完整")
        conn.execute("PRAGMA journal_mode=WAL")
    finally:
        conn.close()


def object_key(now: datetime) -> str:
    return f"{PREFIX}shield-{now:%Y%m%dT%H%M%SZ}.sql.z.enc"


async def _parts(db_path: Path, key: bytes) -> AsyncIterator[bytes]:
    frames = iter_backup(db_path, key)
    part = b""
    while (frame := await asyncio.to_thread(next, frames, None)) is not None:
        part += frame
        if len(part) >= PART_BYTES:
            yield part
            part = b""
    if part:
        yield part


async def backup_database(store: ObjectStore, db_path: Path, key: bytes, now: datetime) -> str:
    """備份並只保留最新 `KEEP` 份。回傳這次上傳的物件名稱。"""
    name = object_key(now)
    await store.upload(name, _parts(db_path, key))
    keys = await store.list_keys(PREFIX)
    for old in keys[:-KEEP]:
        await store.delete(old)
    log.info("DB 備份完成", object=name, deleted=len(keys[:-KEEP]))
    return name
