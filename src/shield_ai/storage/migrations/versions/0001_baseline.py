"""基準點：空的初始 migration

之後各 Phase 的資料表都從這裡往後接。

Revision ID: 0001
Revises:
Create Date: 2026-12-05
"""

from collections.abc import Sequence

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
