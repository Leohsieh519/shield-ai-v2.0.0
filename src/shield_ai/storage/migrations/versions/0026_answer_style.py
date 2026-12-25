"""回答的風格與程度（#597）

`user_profiles`、`user_guild_profiles` 加三個程度；原本的語氣對應到新的風格。

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("user_profiles", "user_guild_profiles")
COLUMNS = ("warmth", "enthusiasm", "formatting")
RENAMED = {"casual": "friendly", "concise": "efficient"}


def _profiles(table: str) -> sa.TableClause:
    return sa.table(table, sa.column("tone", sa.Text()))


def upgrade() -> None:
    for name in TABLES:
        for column in COLUMNS:
            op.add_column(name, sa.Column(column, sa.Boolean(), nullable=True))
        table = _profiles(name)
        for old, new in RENAMED.items():
            op.execute(table.update().where(table.c.tone == old).values(tone=new))


def downgrade() -> None:
    for name in TABLES:
        table = _profiles(name)
        for old, new in RENAMED.items():
            op.execute(table.update().where(table.c.tone == new).values(tone=old))
        # 舊版沒有的風格回到預設
        op.execute(
            table.update()
            .where(table.c.tone.not_in(["casual", "professional", "concise"]))
            .values(tone=None)
        )
        for column in reversed(COLUMNS):
            op.drop_column(name, column)
