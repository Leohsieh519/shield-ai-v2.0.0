import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory

from shield_ai.storage.models import Base, include_name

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
    """migration 跑完的 DB 和 models.py 一致：新增資料表時忘了寫 migration 會失敗。

    FTS5 虛擬表不在 ORM 裡，用和 Alembic 相同的 `include_name` 排除。
    """
    db_path = tmp_path / "m.db"
    command.upgrade(_config(db_path), "head")
    from sqlalchemy import create_engine

    engine = create_engine(f"sqlite:///{db_path}")
    with engine.connect() as conn:
        context = MigrationContext.configure(conn, opts={"include_name": include_name})
        diff = compare_metadata(context, Base.metadata)
    engine.dispose()
    assert diff == []


def test_answer_styles_replace_old_tones(tmp_path: Path) -> None:
    """0026（#597）：原本的語氣對應到新的風格，降級時對應回去，舊版沒有的回到預設。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)
    command.upgrade(config, "0025")
    old = ["casual", "professional", "concise", None]

    def tones() -> list[str | None]:
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT tone FROM user_profiles ORDER BY user_id").fetchall()
        return [row[0] for row in rows]

    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO user_profiles (user_id, tone, updated_at) VALUES (?, ?, '2026-12-25')",
            list(enumerate(old)),
        )
    command.upgrade(config, "0026")
    assert tones() == ["friendly", "professional", "efficient", None]
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE user_profiles SET tone = 'cynical' WHERE user_id = 1")
    command.downgrade(config, "0025")
    assert tones() == ["casual", None, "concise", None]


def test_memories_fts_trigram_finds_chinese(tmp_path: Path) -> None:
    """主機的 SQLite 要支援 FTS5 trigram；中文三個字以上的查詢查得到，且跟著 memories 同步。"""
    db_path = tmp_path / "m.db"
    command.upgrade(_config(db_path), "head")

    def search(conn: sqlite3.Connection, query: str) -> list[int]:
        rows = conn.execute(
            "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ? ORDER BY rowid", (query,)
        ).fetchall()
        return [row[0] for row in rows]

    insert = (
        "INSERT INTO memories (id, owner_type, owner_id, category, content, visibility, source, "
        "confidence, importance, status, use_count, created_at) "
        "VALUES (?, 'user', 1, 'fact', ?, 'anywhere', 'explicit', 1.0, 0.5, 'active', 0, "
        "'2026-12-10 00:00:00')"
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute(insert, (1, "住在台中市西屯區，養了兩隻貓"))
        conn.execute(insert, (2, "下週要去日本東京出差"))
        assert search(conn, "台中市") == [1]
        assert search(conn, "日本東京") == [2]

        conn.execute("UPDATE memories SET content = '搬到高雄市了' WHERE id = 1")
        assert search(conn, "台中市") == []
        assert search(conn, "高雄市") == [1]

        conn.execute("DELETE FROM memories WHERE id = 2")
        assert search(conn, "日本東京") == []


def test_moderation_events_upgrade_and_downgrade(tmp_path: Path) -> None:
    """0007 只加 `moderation_events`：退回 0006 時整張表與索引一起移除（#138）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)

    def indexes(conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='moderation_events'"
        ).fetchall()
        return {row[0] for row in rows if not row[0].startswith("sqlite_")}

    command.upgrade(config, "0007")
    with sqlite3.connect(db_path) as conn:
        assert indexes(conn) == {
            "ix_moderation_events_status_created",
            "ix_moderation_events_user_created",
            "ix_moderation_events_created",
        }
    command.downgrade(config, "0006")
    assert _version(db_path) == "0006"
    with sqlite3.connect(db_path) as conn:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE name='moderation_events'"
        ).fetchall()
        assert tables == [] and indexes(conn) == set()


def test_session_states_upgrade_and_downgrade(tmp_path: Path) -> None:
    """0011：`waiting` 改名 `waiting_answer`；退回時執行中 / 暫停的刪掉，其餘改回（#255）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)
    row = "INSERT INTO sessions VALUES (?, 1, NULL, 2, ?, x'00', '2026-12-18 00:00:00', ?)"

    command.upgrade(config, "0010")
    with sqlite3.connect(db_path) as conn:
        conn.execute(row, ("s1", "waiting", "2026-12-19 00:00:00"))
    command.upgrade(config, "0011")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT status, updated_at FROM sessions").fetchall() == [
            ("waiting_answer", "2026-12-18 00:00:00")
        ]
        conn.execute(
            "INSERT INTO sessions (id, user_id, place_id, status, state, created_at, updated_at,"
            " expires_at) VALUES ('s2', 1, 2, 'paused', x'00', '2026-12-18', '2026-12-18',"
            " '2026-12-19')"
        )
    command.downgrade(config, "0010")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT id, status FROM sessions").fetchall() == [("s1", "waiting")]


def test_conversation_summary_upgrade_and_downgrade(tmp_path: Path) -> None:
    """0012 只在 `conversations` 加兩個欄位（#259）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)

    def columns() -> set[str]:
        with sqlite3.connect(db_path) as conn:
            return {row[1] for row in conn.execute("PRAGMA table_info(conversations)")}

    command.upgrade(config, "0012")
    assert {"summary", "summary_upto"} <= columns()
    command.downgrade(config, "0011")
    assert not {"summary", "summary_upto"} & columns()


def test_episodes_fts_and_downgrade(tmp_path: Path) -> None:
    """0014：`episodes_fts` 跟著標題與摘要同步；退回時表與 trigger 一起移除（#281）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)
    command.upgrade(config, "0014")
    insert = (
        "INSERT INTO episodes (id, user_id, session_id, title, summary, artifacts_json, "
        "visibility, created_at) VALUES (?, 1, 's', ?, ?, '[]', 'anywhere', '2026-12-19 00:00:00')"
    )

    def search(conn: sqlite3.Connection, query: str) -> list[int]:
        rows = conn.execute(
            "SELECT rowid FROM episodes_fts WHERE episodes_fts MATCH ? ORDER BY rowid", (query,)
        ).fetchall()
        return [row[0] for row in rows]

    with sqlite3.connect(db_path) as conn:
        conn.execute(insert, (1, "AI 政策研究", "整理各國的 AI 政策，產出報告"))
        conn.execute(insert, (2, "旅遊規劃", "排了東京五天的行程"))
        assert search(conn, "政策研究") == [1]
        assert search(conn, "東京五天") == [2]
        assert search(conn, "產出報告") == [1]  # 摘要也查得到
        conn.execute("UPDATE episodes SET summary = '改成大阪三天' WHERE id = 2")
        assert search(conn, "東京五天") == [] and search(conn, "大阪三天") == [2]
        conn.execute("DELETE FROM episodes WHERE id = 1")
        assert search(conn, "政策研究") == []

    command.downgrade(config, "-1")
    with sqlite3.connect(db_path) as conn:
        left = conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'episodes%'").fetchall()
        assert left == []


def test_approver_upgrade_and_downgrade(tmp_path: Path) -> None:
    """0013 接在 0014 後面，只在 `guild_settings` 加兩欄；既有的列預設 `self`（#279）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)
    command.upgrade(config, "0014")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO guild_settings (guild_id, prefixes, reply_channels, updated_by, "
            "updated_at) VALUES (1, '[]', '[]', 2, '2026-12-19 00:00:00')"
        )
    command.upgrade(config, "0013")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT approver, approver_role_id FROM guild_settings").fetchall() == [
            ("self", None)
        ]
    command.downgrade(config, "0014")
    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(guild_settings)")}
    assert not {"approver", "approver_role_id"} & columns


def test_tiers_upgrade_and_downgrade(tmp_path: Path) -> None:
    """0015 接在 0013 後面，只加 `tiers`、`tier_grants`（#318）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)

    def tables() -> set[str]:
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'tier%'")
            return {row[0] for row in rows}

    command.upgrade(config, "0015")
    assert tables() == {"tiers", "tier_grants"}
    command.downgrade(config, "0013")
    assert tables() == set()


def test_skills_upgrade_and_downgrade(tmp_path: Path) -> None:
    """0016 接在 0015 後面，只加 `skills`；同一個人不能有兩個同名的（#322）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)
    insert = (
        "INSERT INTO skills (owner_id, name, description, body, created_at, updated_at) "
        "VALUES (?, '週報', 'd', 'b', '2026-12-22 00:00:00', '2026-12-22 00:00:00')"
    )
    command.upgrade(config, "0016")
    with sqlite3.connect(db_path) as conn:
        conn.execute(insert, (1,))
        conn.execute(insert, (2,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, (1,))
    command.downgrade(config, "0015")
    with sqlite3.connect(db_path) as conn:
        left = conn.execute("SELECT name FROM sqlite_master WHERE name = 'skills'").fetchall()
        assert left == []


def test_skill_shares_upgrade_and_downgrade(tmp_path: Path) -> None:
    """0018 只加 `skill_shares`（#322）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)

    def tables() -> set[str]:
        with sqlite3.connect(db_path) as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'skill%'")
            return {row[0] for row in rows}

    command.upgrade(config, "0018")
    assert tables() == {"skills", "skill_shares"}
    with sqlite3.connect(db_path) as conn:
        [(sql,)] = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'skill_shares'")
    assert "AUTOINCREMENT" in sql  # 編號不重複使用：舊的核准按鈕不會對到新內容
    command.downgrade(config, "0016")
    assert tables() == {"skills"}


def test_tier_periods_keep_existing_tiers(tmp_path: Path) -> None:
    """0021：已經有的等級照舊每天重新計算、沒有短時間上限；退回時點數還在（#464）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)
    command.upgrade(config, "0020")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO tiers (id, name, rank, daily_points, is_default) "
            "VALUES ('free', '免費', 0, 20, 1)"
        )
    command.upgrade(config, "0021")
    with sqlite3.connect(db_path) as conn:
        columns = "points, is_default, period, window_points, window_hours"
        assert conn.execute(f"SELECT {columns} FROM tiers").fetchall() == [(20, 1, "day", 0, 0)]
    command.downgrade(config, "0020")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT id, daily_points FROM tiers").fetchall() == [("free", 20)]


def test_scheduled_tasks_upgrade_and_downgrade(tmp_path: Path) -> None:
    """0022 只加 `scheduled_tasks`；編號不重複使用，舊面板的按鈕不會對到新任務（#586）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)
    query = "SELECT sql FROM sqlite_master WHERE name = 'scheduled_tasks'"
    command.upgrade(config, "0022")
    with sqlite3.connect(db_path) as conn:
        [(sql,)] = conn.execute(query)
    assert "AUTOINCREMENT" in sql
    command.downgrade(config, "0021")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute(query).fetchall() == []


def test_task_renewal_keeps_rows_and_ids(tmp_path: Path) -> None:
    """0023 只加兩個欄位；升級與退回都留住任務，編號照樣不重複使用（#586）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)
    command.upgrade(config, "0022")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO scheduled_tasks (user_id, kind, prompt, rule_json, timezone, status,"
            " failures, created_at) VALUES (1, 'run', 'x', '{}', 'Asia/Taipei', 'active', 0,"
            " '2026-12-24 00:00:00')"
        )
    command.upgrade(config, "0023")
    with sqlite3.connect(db_path) as conn:
        query = "SELECT prompt, renew_by, renew_asked_at FROM scheduled_tasks"
        assert conn.execute(query).fetchall() == [("x", None, None)]
    command.downgrade(config, "0022")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT id, prompt FROM scheduled_tasks").fetchall() == [(1, "x")]
        [(sql,)] = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'scheduled_tasks'")
        assert "AUTOINCREMENT" in sql and "renew" not in sql


def test_task_watch_keeps_rows_and_ids(tmp_path: Path) -> None:
    """0024 只加監看的兩個欄位；升級與退回都留住任務，編號照樣不重複使用（#586）。"""
    db_path = tmp_path / "m.db"
    config = _config(db_path)
    command.upgrade(config, "0023")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO scheduled_tasks (user_id, kind, prompt, rule_json, timezone, status,"
            " failures, created_at) VALUES (1, 'run', 'x', '{}', 'Asia/Taipei', 'active', 0,"
            " '2026-12-24 00:00:00')"
        )
    command.upgrade(config, "0024")
    with sqlite3.connect(db_path) as conn:
        query = "SELECT prompt, source_json, seen_text FROM scheduled_tasks"
        assert conn.execute(query).fetchall() == [("x", None, None)]
    command.downgrade(config, "0023")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT id, prompt FROM scheduled_tasks").fetchall() == [(1, "x")]
        [(sql,)] = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'scheduled_tasks'")
        assert "AUTOINCREMENT" in sql and "seen_text" not in sql
