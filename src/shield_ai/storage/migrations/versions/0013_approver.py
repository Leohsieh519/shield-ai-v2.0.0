"""`guild_settings.approver`、`approver_role_id`：核准者規則（P3-4 PR C，#279）

schema 由 Leo、Will 在 #279 確認（2026-12-19）。編號 0013 先保留給這裡，但 #281 的 0014
先合併了，所以照 #281 的約定接在 0014 後面，`alembic heads` 只有一個。

Revision ID: 0013
Revises: 0014
Create Date: 2026-12-19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("guild_settings") as batch:
        batch.add_column(
            sa.Column("approver", sa.Text(), nullable=False, server_default=sa.text("'self'"))
        )
        batch.add_column(sa.Column("approver_role_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("guild_settings") as batch:
        batch.drop_column("approver_role_id")
        batch.drop_column("approver")
