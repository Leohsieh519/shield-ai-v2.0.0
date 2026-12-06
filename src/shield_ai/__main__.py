"""進入點：`python -m shield_ai`（主機上由根目錄的 main.py 呼叫）。"""

import asyncio
import contextlib
import platform

import structlog

from shield_ai import __version__
from shield_ai.app.runner import run
from shield_ai.app.settings import load_settings
from shield_ai.observability.logging import configure_logging
from shield_ai.storage.migrate import upgrade_to_head


def main() -> None:
    settings = load_settings()
    configure_logging(settings.log_level)
    structlog.get_logger(__name__).info(
        "啟動",
        version=__version__,
        python=platform.python_version(),
        # Phase 4 的 Obscura 需要 glibc 2.35 以上（docs/09-deployment.md §4），先記錄下來
        glibc=platform.libc_ver()[1] or None,
        app_env=settings.app_env,
    )
    # 在 event loop 之外跑：Alembic 的 env.py 會自己 asyncio.run。
    upgrade_to_head(settings.database_url)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(settings))


if __name__ == "__main__":
    main()
