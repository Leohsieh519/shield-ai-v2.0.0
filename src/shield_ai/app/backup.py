"""DB 備份的組裝：每日排程，以及備份 / 還原的指令列工具。

    python -m shield_ai.app.backup list                 列出 R2 上的備份
    python -m shield_ai.app.backup now                  立刻備份一次
    python -m shield_ai.app.backup restore <名稱> <新檔案>  還原成新的 SQLite 檔

指令列工具讀同一份 `.env`；只需要 `MASTER_KEY`、`BACKUP_KEY` 與 `BACKUP_R2_*`，
不需要 Discord token（還原演練用，H11）。
"""

import argparse
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiohttp
import structlog
from sqlalchemy.engine import make_url

from shield_ai.app.settings import Settings, decode_key, load_settings
from shield_ai.observability.logging import configure_logging
from shield_ai.storage.backup import PREFIX, backup_database, restore_to
from shield_ai.storage.r2 import R2Client

log = structlog.get_logger(__name__)

# 每天台灣時間 04:00（UTC 20:00）備份；台灣沒有日光節約時間
BACKUP_HOUR_UTC = 20


def sqlite_path(database_url: str) -> Path:
    return Path(make_url(database_url).database or "")


def seconds_until_next(now: datetime, hour_utc: int, minute: int = 0) -> float:
    target = now.replace(hour=hour_utc, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


@asynccontextmanager
async def r2_client(settings: Settings) -> AsyncIterator[R2Client]:
    assert settings.backup_r2_access_key_id and settings.backup_r2_secret_access_key
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600)) as session:
        yield R2Client(
            session,
            account_id=settings.backup_r2_account_id or "",
            access_key_id=settings.backup_r2_access_key_id.get_secret_value(),
            secret_access_key=settings.backup_r2_secret_access_key.get_secret_value(),
            bucket=settings.backup_r2_bucket or "",
        )


async def run_backup(settings: Settings) -> str | None:
    db = sqlite_path(settings.database_url)
    if not db.exists():
        log.warning("DB 檔案不存在，略過備份", path=str(db))
        return None
    assert settings.backup_key is not None  # Settings 驗證過：有 R2 就一定有 BACKUP_KEY
    async with r2_client(settings) as store:
        return await backup_database(store, db, decode_key(settings.backup_key), datetime.now(UTC))


async def daily_backup(settings: Settings) -> None:
    """背景任務：每天備份一次。失敗只記錄，不影響 bot。"""
    while True:
        await asyncio.sleep(seconds_until_next(datetime.now(UTC), BACKUP_HOUR_UTC))
        try:
            await run_backup(settings)
        except Exception:
            log.exception("DB 備份失敗")


async def _cli(args: argparse.Namespace) -> None:
    settings = load_settings(discord_token="unused-by-backup-cli")
    if not settings.backup_enabled:
        raise SystemExit("沒有設定 BACKUP_R2_*，無法使用備份工具")
    if args.command == "now":
        await run_backup(settings)
        return
    async with r2_client(settings) as store:
        if args.command == "list":
            for key in await store.list_keys(PREFIX):
                print(key)
        else:
            assert settings.backup_key is not None
            blob = await store.download(args.name)
            target = Path(args.target)
            await asyncio.to_thread(restore_to, blob, decode_key(settings.backup_key), target)
            print(f"已還原到 {target}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m shield_ai.app.backup")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="列出 R2 上的備份")
    sub.add_parser("now", help="立刻備份一次")
    restore = sub.add_parser("restore", help="還原成新的 SQLite 檔")
    restore.add_argument("name", help="備份名稱（list 列出的）")
    restore.add_argument("target", help="新的 SQLite 檔案路徑（不能已存在）")
    args = parser.parse_args()
    configure_logging("INFO")
    asyncio.run(_cli(args))


if __name__ == "__main__":
    main()
