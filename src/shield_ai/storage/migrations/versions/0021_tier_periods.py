"""`tiers` 的週期與短時間上限、`point_windows`（#464）

已經有的等級照舊：每天重新計算、沒有短時間上限。

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("tiers") as batch:
        batch.alter_column("daily_points", new_column_name="points")
        batch.add_column(sa.Column("period", sa.Text(), nullable=False, server_default="day"))
        batch.add_column(
            sa.Column("window_points", sa.Integer(), nullable=False, server_default="0")
        )
        batch.add_column(
            sa.Column("window_hours", sa.Integer(), nullable=False, server_default="0")
        )
    op.create_table(
        "point_windows",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_point_windows")),
    )


def downgrade() -> None:
    op.drop_table("point_windows")
    with op.batch_alter_table("tiers") as batch:
        batch.drop_column("window_hours")
        batch.drop_column("window_points")
        batch.drop_column("period")
        batch.alter_column("points", new_column_name="daily_points")
