import sqlite3
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory

from shield_ai.storage.models import Base

ROOT = Path(__file__).resolve().parents[3]


def _config(db_path: Path) -> Config:
    config = Config(ROOT / "alembic.ini")
    config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path}")
    return config


def _version(db_path: Path) -> str | None:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    return None if row is None else str(row[0])


def test_upgrade_and_downgrade_on_empty_db(tmp_path: Path) -> None:
    db_path = tmp_path / "m.db"
    config = _config(db_path)
    head = ScriptDirectory.from_config(config).get_current_head()

    command.upgrade(config, "head")
    assert _version(db_path) == head
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    command.downgrade(config, "base")
    assert _version(db_path) is None


def test_alembic_ini_is_ascii() -> None:
    """Alembic 用系統地區編碼讀 alembic.ini，繁中 Windows 是 cp950，非 ASCII 會讀不了（#49）。"""
    assert (ROOT / "alembic.ini").read_bytes().isascii()


def test_single_head() -> None:
    script = ScriptDirectory.from_config(Config(ROOT / "alembic.ini"))
    assert len(script.get_heads()) == 1


def test_models_match_migrations(tmp_path: Path) -> None:
    """migration 跑完的 DB 和 models.py 一致：新增資料表時忘了寫 migration 會失敗。"""
    db_path = tmp_path / "m.db"
    command.upgrade(_config(db_path), "head")
    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{db_path}")
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == []
