"""`scheduled_tasks`：重複的排程每 30 天續期（Phase 4 PR C，#586）

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("scheduled_tasks", sa.Column("renew_by", sa.DateTime(), nullable=True))
    op.add_column("scheduled_tasks", sa.Column("renew_asked_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    # 不能用 batch：SQLite 會重建資料表，編號不重複使用的設定可能不見
    op.drop_column("scheduled_tasks", "renew_asked_at")
    op.drop_column("scheduled_tasks", "renew_by")
