"""`reset_cards`、`usage_resets`：重置卡與重置紀錄（P3-7 PR E1，#318）

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "reset_cards",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("campaign_id", sa.Integer(), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["campaign_id"],
            ["campaigns.id"],
            name=op.f("fk_reset_cards_campaign_id_campaigns"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_reset_cards")),
    )
    op.create_index("ix_reset_cards_user_id", "reset_cards", ["user_id"])
    op.create_table(
        "usage_resets",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("created_by", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_usage_resets")),
    )
    op.create_index("ix_usage_resets_user_id", "usage_resets", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_usage_resets_user_id", table_name="usage_resets")
    op.drop_table("usage_resets")
    op.drop_index("ix_reset_cards_user_id", table_name="reset_cards")
    op.drop_table("reset_cards")
