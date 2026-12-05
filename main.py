"""主機（Pterodactyl）的入口：`python /home/container/main.py`。

面板的啟動指令固定是 git pull → pip install -r requirements.txt → python main.py
（docs/09-deployment.md §6）。開發時請改用 `uv run python -m shield_ai`。

這裡只做主機上才需要的準備，然後交給 shield_ai。v1 的入口已改名為 main_v1.py（只當參考）。
"""

import shutil
import sys
from pathlib import Path

REQUIRED_PYTHON = (3, 12)
ROOT = Path(__file__).resolve().parent
HOST_HOME = Path("/home/container")


def _disable_pip_cache() -> None:
    """主機的 HOME 就是 /home/container，pip 快取會一直累積在 .cache/pip（docs/09 §4）。

    repo 裡放 pip.conf 沒用（pip 不讀目前目錄），所以寫到使用者層級的設定檔。
    只在主機上做，不動開發者電腦上的 pip 設定。
    """
    if Path.home() != HOST_HOME:
        return
    conf = HOST_HOME / ".config" / "pip" / "pip.conf"
    if not conf.exists():
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text("[global]\nno-cache-dir = true\n", encoding="utf-8")
    shutil.rmtree(HOST_HOME / ".cache" / "pip", ignore_errors=True)


def main() -> None:
    if sys.version_info[:2] != REQUIRED_PYTHON:
        sys.exit(f"需要 Python {REQUIRED_PYTHON[0]}.{REQUIRED_PYTHON[1]}，目前是 {sys.version}")
    _disable_pip_cache()
    # 主機的 pip 只安裝相依（requirements.txt 不含本專案），所以直接從 src/ 載入
    sys.path.insert(0, str(ROOT / "src"))

    from shield_ai.__main__ import main as run

    run()


if __name__ == "__main__":
    main()
