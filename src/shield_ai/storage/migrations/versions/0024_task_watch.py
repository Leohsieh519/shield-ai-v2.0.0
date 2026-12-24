"""`scheduled_tasks`：監看的來源與上次的內容（Phase 4 PR E，#586）

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("scheduled_tasks", sa.Column("source_json", sa.JSON(), nullable=True))
    op.add_column("scheduled_tasks", sa.Column("seen_text", sa.Text(), nullable=True))


def downgrade() -> None:
    # 不能用 batch：SQLite 會重建資料表，編號不重複使用的設定可能不見
    op.drop_column("scheduled_tasks", "seen_text")
    op.drop_column("scheduled_tasks", "source_json")
