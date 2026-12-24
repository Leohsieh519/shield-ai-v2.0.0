"""`user_profiles`：監看的勿擾時段（Phase 4 PR E，#586）

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("user_profiles", sa.Column("quiet_hours", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("user_profiles", "quiet_hours")
