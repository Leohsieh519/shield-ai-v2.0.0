"""對話的滾動摘要：`conversations` 加 `summary`、`summary_upto`（#259）

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("conversations") as batch:
        batch.add_column(sa.Column("summary", sa.LargeBinary(), nullable=True))
        batch.add_column(sa.Column("summary_upto", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("conversations") as batch:
        batch.drop_column("summary_upto")
        batch.drop_column("summary")
