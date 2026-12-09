import os
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from sqlalchemy import Integer, select
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from shield_ai.storage.db import create_engine
from shield_ai.storage.types import COMPRESS_THRESHOLD, CompressedText, EncryptedCompressed

KEY = os.urandom(32)
WRONG_KEY = os.urandom(32)
_current_key = KEY

SHORT = "你好，輝盾"
LONG = "這是一段很長的對話內容，會被壓縮。The quick brown fox. " * 40
SECRET = "password=hunter2-超級機密"


class _TestBase(DeclarativeBase):
    """測試專用的暫時資料表，不放進 migration。"""


class Sample(_TestBase):
    __tablename__ = "sample"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    text: Mapped[str | None] = mapped_column(CompressedText)
    secret: Mapped[str | None] = mapped_column(EncryptedCompressed(lambda: _current_key))


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "types.db"


@pytest.fixture
async def engine(db_path: Path) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(_TestBase.metadata.create_all)
    yield engine
    await engine.dispose()


async def _insert(engine: AsyncEngine, **values: str | None) -> None:
    async with engine.begin() as conn:
        await conn.execute(Sample.__table__.insert().values(id=1, **values))


async def _read(engine: AsyncEngine, column: str) -> str | None:
    async with engine.connect() as conn:
        result = await conn.execute(select(getattr(Sample, column)).where(Sample.id == 1))
        return result.scalar_one()  # type: ignore[no-any-return]


def _raw(db_path: Path, column: str) -> bytes:
    with sqlite3.connect(db_path) as conn:
        value: bytes = conn.execute(f"SELECT {column} FROM sample WHERE id = 1").fetchone()[0]
    return value


async def test_short_text_stored_as_is(engine: AsyncEngine, db_path: Path) -> None:
    await _insert(engine, text=SHORT)
    assert _raw(db_path, "text") == b"\x00" + SHORT.encode()
    assert await _read(engine, "text") == SHORT


async def test_long_text_compressed(engine: AsyncEngine, db_path: Path) -> None:
    assert len(LONG.encode()) > COMPRESS_THRESHOLD
    await _insert(engine, text=LONG)
    raw = _raw(db_path, "text")
    assert raw[0] == 1
    assert len(raw) < len(LONG.encode()) / 2
    assert await _read(engine, "text") == LONG


async def test_threshold_boundary(engine: AsyncEngine, db_path: Path) -> None:
    value = "a" * COMPRESS_THRESHOLD
    await _insert(engine, text=value)
    assert _raw(db_path, "text")[0] == 0
    assert await _read(engine, "text") == value


async def test_null(engine: AsyncEngine) -> None:
    await _insert(engine, text=None, secret=None)
    assert await _read(engine, "text") is None
    assert await _read(engine, "secret") is None


@pytest.mark.parametrize("value", [SECRET, LONG])
async def test_encrypted_round_trip_without_plaintext(
    engine: AsyncEngine, db_path: Path, value: str
) -> None:
    await _insert(engine, secret=value)
    raw = _raw(db_path, "secret")
    assert raw[0] == 1  # 金鑰版本
    assert value.encode() not in raw
    assert b"hunter2" not in raw
    assert await _read(engine, "secret") == value
    # 整個 DB 檔（含 WAL）都看不到明文
    disk = b"".join(p.read_bytes() for p in db_path.parent.glob("types.db*"))
    assert b"hunter2" not in disk


async def test_encrypted_long_text_compressed_first(engine: AsyncEngine, db_path: Path) -> None:
    await _insert(engine, secret=LONG)
    assert len(_raw(db_path, "secret")) < len(LONG.encode()) / 2


async def test_wrong_key_cannot_decrypt(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _insert(engine, secret=SECRET)
    monkeypatch.setattr(__name__ + "._current_key", WRONG_KEY)
    with pytest.raises(InvalidTag):
        await _read(engine, "secret")


def test_utc_datetime_round_trip() -> None:
    from datetime import UTC, datetime, timedelta, timezone

    from shield_ai.storage.types import UTCDateTime

    column = UTCDateTime()
    taipei = datetime(2026, 12, 6, 20, tzinfo=timezone(timedelta(hours=8)))
    stored = column.process_bind_param(taipei, None)  # type: ignore[arg-type]
    assert stored == datetime(2026, 12, 6, 12)  # 轉成 UTC、去掉時區
    assert column.process_result_value(stored, None) == datetime(2026, 12, 6, 12, tzinfo=UTC)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="時區"):
        column.process_bind_param(datetime(2026, 12, 6), None)  # type: ignore[arg-type]


def test_seal_roundtrip() -> None:
    from shield_ai.storage.types import seal, unseal

    key = os.urandom(32)
    sealed = seal(key, "sk-1,sk-2")
    assert b"sk-1" not in sealed and unseal(key, sealed) == "sk-1,sk-2"
