"""回顧記憶：`episodes` + `episodes_fts`（P3-10，#281、#253 第 5 點）

`episodes_fts` 和 `memories_fts` 一樣是 FTS5 trigram、external content，
由三個 trigger 同步 `title` 與 `summary`。

`down_revision` 暫時接 0012：#279 的 0013 還沒合併。哪一邊先合併，另一邊跟上 `main` 時
改成接在它後面，`alembic heads` 只會有一個（#281）。

Revision ID: 0014
Revises: 0012
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FTS_UP = [
    "CREATE VIRTUAL TABLE episodes_fts USING fts5("
    "title, summary, content='episodes', content_rowid='id', tokenize='trigram')",
    "CREATE TRIGGER episodes_fts_insert AFTER INSERT ON episodes BEGIN "
    "INSERT INTO episodes_fts(rowid, title, summary) VALUES (new.id, new.title, new.summary); END",
    "CREATE TRIGGER episodes_fts_delete AFTER DELETE ON episodes BEGIN "
    "INSERT INTO episodes_fts(episodes_fts, rowid, title, summary) "
    "VALUES ('delete', old.id, old.title, old.summary); END",
    "CREATE TRIGGER episodes_fts_update AFTER UPDATE OF title, summary ON episodes BEGIN "
    "INSERT INTO episodes_fts(episodes_fts, rowid, title, summary) "
    "VALUES ('delete', old.id, old.title, old.summary); "
    "INSERT INTO episodes_fts(rowid, title, summary) VALUES (new.id, new.title, new.summary); END",
]

_FTS_DOWN = [
    "DROP TRIGGER episodes_fts_update",
    "DROP TRIGGER episodes_fts_delete",
    "DROP TRIGGER episodes_fts_insert",
    "DROP TABLE episodes_fts",
]


def upgrade() -> None:
    op.create_table(
        "episodes",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("artifacts_json", sa.JSON(), nullable=False),
        sa.Column("visibility", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_episodes")),
    )
    op.create_index("ix_episodes_user", "episodes", ["user_id", "created_at"])
    for statement in _FTS_UP:
        op.execute(statement)


def downgrade() -> None:
    for statement in _FTS_DOWN:
        op.execute(statement)
    op.drop_index("ix_episodes_user", table_name="episodes")
    op.drop_table("episodes")
