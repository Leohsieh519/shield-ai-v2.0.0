"""`user_profiles.billing_notice`：上次說明計費狀態的時間（P3-7 PR B2，#318）

編號 0017 先登記給這裡，但 #322 的 0018 先合併了，所以照 #322 的約定接在 0018 後面，
`alembic heads` 只有一個。

Revision ID: 0017
Revises: 0018
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("user_profiles") as batch:
        batch.add_column(sa.Column("billing_notice", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("user_profiles") as batch:
        batch.drop_column("billing_notice")
