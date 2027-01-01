"""自訂助理：`assistants`、`assistant_choices`，對話記錄是哪個助理（#724）

Revision ID: 0028
Revises: 0027
Create Date: 2027-01-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "assistants",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("icon", sa.Text(), nullable=False),
        sa.Column("persona", sa.Text(), nullable=False),
        sa.Column("model_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["model_id"], ["models.id"], name=op.f("fk_assistants_model_id_models")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assistants")),
        sa.UniqueConstraint("owner_id", "name", name=op.f("uq_assistants_owner_id")),
        sqlite_autoincrement=True,
    )
    op.create_table(
        "assistant_choices",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("place_id", sa.BigInteger(), nullable=False),
        sa.Column("assistant", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "place_id", name=op.f("pk_assistant_choices")),
    )
    op.add_column("conversations", sa.Column("assistant", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("conversations", "assistant")
    op.drop_table("assistant_choices")
    op.drop_table("assistants")
