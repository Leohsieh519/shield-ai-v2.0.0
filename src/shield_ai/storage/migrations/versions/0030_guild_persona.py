"""伺服器人設：`guild_settings.persona_name`、`persona`（#734）

Revision ID: 0030
Revises: 0029
Create Date: 2027-01-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("guild_settings", sa.Column("persona_name", sa.Text(), nullable=True))
    op.add_column("guild_settings", sa.Column("persona", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("guild_settings", "persona")
    op.drop_column("guild_settings", "persona_name")
