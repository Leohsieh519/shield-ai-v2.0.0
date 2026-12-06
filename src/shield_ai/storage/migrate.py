"""啟動時把 DB 升到最新版本（主機沒有 shell，不能手動跑 `alembic upgrade`）。"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

MIGRATIONS = Path(__file__).resolve().parent / "migrations"


def upgrade_to_head(database_url: str) -> None:
    """同步函式：Alembic 的 env.py 會自己 `asyncio.run`，所以要在 event loop 之外呼叫。

    不讀 alembic.ini，直接指定 migration 目錄：主機上的工作目錄不一定是 repo 根目錄。
    """
    url = make_url(database_url)
    if url.get_backend_name() == "sqlite" and url.database:
        # SQLite 會建檔案、不會建資料夾（例如全新環境還沒有 data/）。
        Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, "head")
