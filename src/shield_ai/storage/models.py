"""ORM 的共同基底。各 Phase 的 Issue 在這裡加資料表，再用
`alembic revision --autogenerate` 產生 migration。
"""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

# 約束一律有固定名稱：SQLite 的 ALTER 要靠 Alembic batch 模式重建資料表，
# 沒有名稱的約束之後無法刪除或修改。
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
