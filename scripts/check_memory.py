"""CI 記憶體門檻檢查（docs/09-deployment.md §3.2）。

在全新的行程裡載入 bot 執行期會用到的模組並建立 ShieldBot（不連 Discord），
量最大 RSS；超過門檻就失敗，防止不小心引入大型相依。

用法：uv run python scripts/check_memory.py --max-mb 120
只在 Linux / macOS 執行（CI 是 Linux）；Windows 沒有 resource 模組。
"""

import argparse
import asyncio
import resource
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def max_rss_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux 的單位是 KB，macOS 是 bytes
    return rss / 1024 / 1024 if sys.platform == "darwin" else rss / 1024


async def _build_bot(state_dir: Path) -> None:
    from shield_ai.adapters.discord.client import ShieldBot

    bot = ShieldBot(dev_guild_id=None, sync_state_path=state_dir / "sync.sha256")
    await bot.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-mb", type=float, required=True)
    args = parser.parse_args()

    # 執行期會載入的模組：入口（設定、日誌、Discord）與 storage；
    # 收到附件才延遲載入的解析器（pypdf、docx、xlsx、pptx）也算進去（docs/12-attachments-and-media.md §4）
    import docx  # noqa: F401
    import openpyxl  # noqa: F401
    import pptx  # noqa: F401
    import pypdf  # noqa: F401

    import shield_ai.__main__  # noqa: F401
    import shield_ai.storage.db  # noqa: F401
    import shield_ai.storage.models  # noqa: F401
    import shield_ai.storage.types  # noqa: F401

    with TemporaryDirectory() as tmp:
        asyncio.run(_build_bot(Path(tmp)))

    used = max_rss_mb()
    print(f"載入模組並建立 bot 後的最大 RSS：{used:.1f} MB（門檻 {args.max_mb:.0f} MB）")
    if used > args.max_mb:
        print(f"::error::記憶體 {used:.1f} MB 超過門檻 {args.max_mb:.0f} MB")
        sys.exit(1)


if __name__ == "__main__":
    main()
