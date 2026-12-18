"""Session 持久化：`sessions` 加上執行中 / 暫停的狀態與卡片位置（#255）

介面由 Leo、Will 在 #253 確認（2026-12-18）。`waiting` 改名 `waiting_answer`。

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("sessions") as batch:
        batch.add_column(sa.Column("card_channel_id", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("card_message_id", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("updated_at", sa.DateTime(), nullable=True))
    op.execute("UPDATE sessions SET status = 'waiting_answer' WHERE status = 'waiting'")
    op.execute("UPDATE sessions SET updated_at = created_at")
    with op.batch_alter_table("sessions") as batch:
        batch.alter_column("updated_at", existing_type=sa.DateTime(), nullable=False)


def downgrade() -> None:
    # 舊版只認得等待回答：執行中 / 暫停的 Session 接不下去，直接刪掉
    op.execute("DELETE FROM sessions WHERE status IN ('running', 'paused')")
    op.execute("UPDATE sessions SET status = 'waiting' WHERE status = 'waiting_answer'")
    with op.batch_alter_table("sessions") as batch:
        batch.drop_column("updated_at")
        batch.drop_column("card_message_id")
        batch.drop_column("card_channel_id")
