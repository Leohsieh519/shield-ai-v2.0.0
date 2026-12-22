import secrets
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag

from shield_ai.storage import backup
from shield_ai.storage.backup import (
    BackupError,
    backup_database,
    iter_backup,
    restore_to,
)
from shield_ai.storage.migrate import upgrade_to_head
from shield_ai.storage.types import CompressedText, EncryptedCompressed

BACKUP_KEY = secrets.token_bytes(32)
MASTER_KEY = secrets.token_bytes(32)
NOW = datetime(2026, 12, 5, 20, 0, tzinfo=UTC)
LONG = "繁體中文的長內容。" * 200


class FakeStore:
    def __init__(self, keys: list[str] | None = None) -> None:
        self.objects: dict[str, bytes] = dict.fromkeys(keys or [], b"")
        self.parts: list[bytes] = []
        self.on_part: list[object] = []

    async def upload(self, key: str, parts: AsyncIterator[bytes]) -> None:
        data = b""
        async for part in parts:
            self.parts.append(part)
            for check in self.on_part:
                check()  # type: ignore[operator]
            data += part
        self.objects[key] = data

    async def list_keys(self, prefix: str) -> list[str]:
        return sorted(k for k in self.objects if k.startswith(prefix))

    async def delete(self, key: str) -> None:
        del self.objects[key]

    async def download(self, key: str) -> bytes:
        return self.objects[key]


def _make_db(path: Path, rows: int = 3) -> None:
    text = CompressedText()
    secret = EncryptedCompressed(lambda: MASTER_KEY)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body BLOB, secret BLOB, memo TEXT)")
    for i in range(rows):
        conn.execute(
            "INSERT INTO notes VALUES (?, ?, ?, ?)",
            (
                i,
                text.process_bind_param(LONG + str(i), None),  # type: ignore[arg-type]
                secret.process_bind_param(f"鑰匙圈 {i}", None),  # type: ignore[arg-type]
                "含換行\n與 'quote'; 的文字",
            ),
        )
    conn.commit()
    conn.close()


RANDOM_ROWS = 200


def _add_random_rows(path: Path) -> None:
    """隨機內容壓不太小，zlib 才會吐出足夠的資料、切成多框與多段。"""
    with sqlite3.connect(path) as conn:
        conn.executemany(
            "INSERT INTO notes (memo) VALUES (?)",
            [(secrets.token_hex(512),) for _ in range(RANDOM_ROWS)],
        )


async def _backup(tmp_path: Path, store: FakeStore) -> tuple[Path, str]:
    db = tmp_path / "shield.db"
    _make_db(db)
    name = await backup_database(store, db, BACKUP_KEY, NOW)
    return db, name


async def test_round_trip_keeps_rows_and_decrypts(tmp_path: Path) -> None:
    store = FakeStore()
    db, name = await _backup(tmp_path, store)
    assert name == "backups/shield-20261205T200000Z.sql.z.enc"

    target = tmp_path / "restored.db"
    restore_to(store.objects[name], BACKUP_KEY, target)

    query = "SELECT id, body, secret, memo FROM notes ORDER BY id"
    src = sqlite3.connect(db).execute(query).fetchall()
    out = sqlite3.connect(target).execute(query).fetchall()
    assert out == src
    secret = EncryptedCompressed(lambda: MASTER_KEY)
    assert secret.process_result_value(out[1][2], None) == "鑰匙圈 1"  # type: ignore[arg-type]
    assert CompressedText().process_result_value(out[0][1], None) == LONG + "0"  # type: ignore[arg-type]
    conn = sqlite3.connect(target)
    assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


async def test_backup_is_encrypted_and_compressed(tmp_path: Path) -> None:
    store = FakeStore()
    db, name = await _backup(tmp_path, store)
    blob = store.objects[name]
    assert "繁體中文".encode() not in blob
    assert b"CREATE TABLE" not in blob
    assert len(blob) < db.stat().st_size


async def test_no_full_copy_on_disk_during_backup(tmp_path: Path) -> None:
    store = FakeStore()
    before: set[str] = set()

    def check() -> None:
        # 上傳進行中，DB 目錄裡不能多出 DB 檔以外的東西（例如完整的匯出檔）
        names = {p.name for p in tmp_path.iterdir()}
        assert names <= before | {"shield.db-journal"}

    db = tmp_path / "shield.db"
    _make_db(db)
    before = {p.name for p in tmp_path.iterdir()}  # noqa: ASYNC240
    store.on_part.append(check)
    await backup_database(store, db, BACKUP_KEY, NOW)
    assert store.parts


async def test_many_frames_and_parts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup, "FRAME_BYTES", 64)
    monkeypatch.setattr(backup, "PART_BYTES", 256)
    store = FakeStore()
    db = tmp_path / "shield.db"
    _make_db(db, rows=50)
    _add_random_rows(db)
    name = await backup_database(store, db, BACKUP_KEY, NOW)
    assert len(store.parts) > 1
    restore_to(store.objects[name], BACKUP_KEY, tmp_path / "r.db")
    count = sqlite3.connect(tmp_path / "r.db").execute("SELECT count(*) FROM notes").fetchone()
    assert count[0] == 50 + RANDOM_ROWS


async def test_keeps_latest_seven(tmp_path: Path) -> None:
    old = [f"backups/shield-2026110{i}T200000Z.sql.z.enc" for i in range(1, 9)]
    store = FakeStore(old)
    _, name = await _backup(tmp_path, store)
    keys = await store.list_keys("backups/")
    assert len(keys) == 7
    assert name in keys
    assert old[0] not in keys and old[1] not in keys


async def test_wrong_key_fails(tmp_path: Path) -> None:
    store = FakeStore()
    _, name = await _backup(tmp_path, store)
    with pytest.raises(InvalidTag):
        restore_to(store.objects[name], secrets.token_bytes(32), tmp_path / "r.db")


async def test_truncated_backup_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup, "FRAME_BYTES", 64)
    store = FakeStore()
    db = tmp_path / "shield.db"
    _make_db(db, rows=20)
    _add_random_rows(db)
    name = await backup_database(store, db, BACKUP_KEY, NOW)
    frames = list(iter_backup(db, BACKUP_KEY))
    assert len(frames) > 3
    truncated = b"".join(frames[:-1])  # 少了最後一框
    with pytest.raises(BackupError, match="不完整"):
        restore_to(truncated, BACKUP_KEY, tmp_path / "r.db")
    assert name


async def test_restore_refuses_existing_target(tmp_path: Path) -> None:
    store = FakeStore()
    db, name = await _backup(tmp_path, store)
    with pytest.raises(BackupError, match="已經存在"):
        restore_to(store.objects[name], BACKUP_KEY, db)


def test_restores_chinese_split_across_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backup, "FRAME_BYTES", 64)
    db = tmp_path / "shield.db"
    _make_db(db)
    # 隨機的中文字：很多框會切在一個字的中間
    rows = [
        ("".join(chr(0x4E00 + secrets.randbelow(20000)) for _ in range(500)),) for _ in range(200)
    ]
    with sqlite3.connect(db) as conn:
        conn.executemany("INSERT INTO notes (memo) VALUES (?)", rows)
    restore_to(b"".join(iter_backup(db, BACKUP_KEY)), BACKUP_KEY, tmp_path / "r.db")
    query = "SELECT id, memo FROM notes ORDER BY id"
    assert (
        sqlite3.connect(tmp_path / "r.db").execute(query).fetchall()
        == sqlite3.connect(db).execute(query).fetchall()
    )


def test_restores_real_schema_with_full_text_search(tmp_path: Path) -> None:
    db, target = tmp_path / "shield.db", tmp_path / "r.db"
    upgrade_to_head(f"sqlite+aiosqlite:///{db}")
    with sqlite3.connect(db) as conn:
        for i in range(3):
            conn.execute(
                "INSERT INTO episodes (user_id, session_id, title, summary, artifacts_json, "
                "visibility, created_at) VALUES (1, 's', ?, '整理台北景點;\n含換行', '[]', "
                "'anywhere', '2026-12-22 00:00:00')",
                (f"台北旅遊{i}",),
            )
    restore_to(b"".join(iter_backup(db, BACKUP_KEY)), BACKUP_KEY, target)

    conn = sqlite3.connect(target)
    schema = "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
    assert conn.execute(schema).fetchall() == sqlite3.connect(db).execute(schema).fetchall()
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    found = "SELECT rowid FROM episodes_fts WHERE episodes_fts MATCH '台北旅'"
    assert conn.execute(found).fetchall() == [(1,), (2,), (3,)]
    # trigger 照樣同步索引，索引和內容一致
    conn.execute("DELETE FROM episodes WHERE id = 2")
    assert conn.execute(found).fetchall() == [(1,), (3,)]
    conn.execute("INSERT INTO episodes_fts(episodes_fts, rank) VALUES ('integrity-check', 1)")
    conn.close()
    upgrade_to_head(f"sqlite+aiosqlite:///{target}")  # 還原後 bot 能照常啟動
