"""省空間、可加密的欄位型別（docs/09-deployment.md §4）。

`CompressedText` 存成 bytes：第 1 個 byte 是格式標記，後面是內容。

| 標記 | 內容 |
|---|---|
| `0` | UTF-8 原文（200 bytes 以下不壓縮） |
| `1` | zlib 壓縮後的 UTF-8 |

之後要換 zstd 只要加新標記，舊資料照樣讀得到。

`EncryptedCompressed` 先用上面的格式壓縮，再用 AES-256-GCM 加密：

    [金鑰版本 1 byte][nonce 12 bytes][密文 + 16 bytes tag]

金鑰版本讓之後更換 `MASTER_KEY` 時新舊資料可以並存（09 文件 §4「金鑰更換」）；
目前只有版本 1。
"""

import os
import zlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import DateTime, LargeBinary
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

COMPRESS_THRESHOLD = 200
_RAW = 0
_ZLIB = 1

KEY_VERSION = 1
_NONCE_BYTES = 12


def compress_text(value: str) -> bytes:
    data = value.encode("utf-8")
    if len(data) <= COMPRESS_THRESHOLD:
        return bytes([_RAW]) + data
    return bytes([_ZLIB]) + zlib.compress(data)


def decompress_text(value: bytes) -> str:
    marker, body = value[0], value[1:]
    if marker == _RAW:
        return body.decode("utf-8")
    if marker == _ZLIB:
        return zlib.decompress(body).decode("utf-8")
    raise ValueError(f"未知的壓縮格式標記：{marker}")


def seal(key: bytes, value: str) -> bytes:
    """壓縮再用 AES-256-GCM 加密（格式見模組說明）。"""
    nonce = os.urandom(_NONCE_BYTES)
    return bytes([KEY_VERSION]) + nonce + AESGCM(key).encrypt(nonce, compress_text(value), None)


def unseal(key: bytes, data: bytes) -> str:
    if data[0] != KEY_VERSION:
        raise ValueError(f"未知的金鑰版本：{data[0]}")
    nonce, sealed = data[1 : 1 + _NONCE_BYTES], data[1 + _NONCE_BYTES :]
    # 金鑰錯誤或資料被竄改時，AESGCM 會丟出 cryptography 的 InvalidTag
    return decompress_text(AESGCM(key).decrypt(nonce, sealed, None))


class CompressedText(TypeDecorator[str]):
    """大型文字欄位：超過 200 bytes 才用 zlib 壓縮。"""

    impl = LargeBinary
    cache_ok = True

    def process_bind_param(self, value: str | None, dialect: Dialect) -> bytes | None:
        return None if value is None else compress_text(value)

    def process_result_value(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else decompress_text(bytes(value))


class EncryptedCompressed(TypeDecorator[str]):
    """先壓縮再加密的文字欄位。

    `key` 是回傳 32 bytes 金鑰的函式：欄位型別在定義資料表時就要建立，
    金鑰卻要等啟動、讀完設定（`MASTER_KEY`）才拿得到，所以用函式延後取得。
    """

    impl = LargeBinary
    cache_ok = False

    def __init__(self, key: Callable[[], bytes]) -> None:
        super().__init__()
        self._key = key

    def process_bind_param(self, value: str | None, dialect: Dialect) -> bytes | None:
        return None if value is None else seal(self._key(), value)

    def process_result_value(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else unseal(self._key(), bytes(value))


class UTCDateTime(TypeDecorator[datetime]):
    """時間欄位：一律存 UTC、讀出來是帶時區的 `datetime`。

    SQLite 不保存時區，讀回來的是 naive `datetime`，直接和 `datetime.now(UTC)` 比較會出錯；
    這裡統一轉成 UTC 存、讀出時補上 UTC。換成 PostgreSQL 時行為相同。
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("時間必須帶時區（例如 datetime.now(UTC)）")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)
