"""`/設定` 其餘分頁的欄位：思考強度、通知、隱私，與只套用在某個伺服器的覆寫（#135）

schema 由 Leo 在 #135 確認（2026-12-11）。一次加齊，之後的分頁不用再改 schema。

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PROFILE_COLUMNS = (
    ("reasoning_effort", sa.Text()),
    ("notify_mode", sa.Text()),
    ("allow_dm", sa.Boolean()),
    ("retention_days", sa.Integer()),
    ("incognito_default", sa.Boolean()),
    ("allow_quote", sa.Boolean()),
)


def upgrade() -> None:
    with op.batch_alter_table("user_profiles") as batch:
        for name, type_ in PROFILE_COLUMNS:
            batch.add_column(sa.Column(name, type_, nullable=True))
    op.create_table(
        "user_guild_profiles",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("tone", sa.Text(), nullable=True),
        sa.Column("length", sa.Text(), nullable=True),
        sa.Column("emoji", sa.Boolean(), nullable=True),
        sa.Column("cite_sources", sa.Boolean(), nullable=True),
        sa.Column("custom_style", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "guild_id", name=op.f("pk_user_guild_profiles")),
    )


def downgrade() -> None:
    op.drop_table("user_guild_profiles")
    with op.batch_alter_table("user_profiles") as batch:
        for name, _ in reversed(PROFILE_COLUMNS):
            batch.drop_column(name)
