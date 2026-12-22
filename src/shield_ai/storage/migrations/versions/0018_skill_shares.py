"""`skill_shares`：分享到伺服器的 Skill 與審核狀態（P3-11 PR C1，#322）

0017 是另一邊登記的 `billing_notice`；誰後合併，就由誰把 `down_revision` 改成接在另一個後面。

Revision ID: 0018
Revises: 0016
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "skill_shares",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("skill_id", sa.Integer(), nullable=False),
        sa.Column("guild_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("requested_at", sa.DateTime(), nullable=False),
        sa.Column("decided_by", sa.BigInteger(), nullable=True),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["skill_id"],
            ["skills.id"],
            name=op.f("fk_skill_shares_skill_id_skills"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_skill_shares")),
        # 編號不重複使用（見 `SkillShare`）
        sqlite_autoincrement=True,
    )
    op.create_index("ix_skill_shares_guild_status", "skill_shares", ["guild_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_skill_shares_guild_status", table_name="skill_shares")
    op.drop_table("skill_shares")
