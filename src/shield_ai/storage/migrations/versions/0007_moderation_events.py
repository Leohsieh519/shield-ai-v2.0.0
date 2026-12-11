"""審查事件 `moderation_events`（#138）

和 #135 撞號時，後合併的那個改編號與 `down_revision`。

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "moderation_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=True),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=True),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("verdict", sa.Text(), nullable=False),
        sa.Column("categories", sa.JSON(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("excerpt", sa.LargeBinary(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("resolved_by", sa.BigInteger(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_moderation_events")),
    )
    op.create_index(
        "ix_moderation_events_status_created", "moderation_events", ["status", "created_at"]
    )
    op.create_index(
        "ix_moderation_events_user_created", "moderation_events", ["user_id", "created_at"]
    )
    op.create_index("ix_moderation_events_created", "moderation_events", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_moderation_events_created", table_name="moderation_events")
    op.drop_index("ix_moderation_events_user_created", table_name="moderation_events")
    op.drop_index("ix_moderation_events_status_created", table_name="moderation_events")
    op.drop_table("moderation_events")
