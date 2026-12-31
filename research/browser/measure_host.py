"""在 bot 主機上量自己寫的輕量瀏覽器（#707 研究用原型）。只手動執行，不影響 bot 的功能。

用法和 `scripts/measure_browser.py` 一樣（主機沒有終端機，也只能跑一個程式）：
1. 面板 Startup 的入口檔名從 `main.py` 改成 `research/browser/measure_host.py`，按 Restart。
2. 等主控台印出「量完了」，把結果複製下來。
3. 入口檔名改回 `main.py`，按 Restart。

量的時候 bot 是離線的。JS 引擎（quickjs-ng，2.5 MB）從 PyPI 下載到 `bin/`，核對雜湊後才使用，
量完就刪除；不會動到 bot 的套件。
"""

import asyncio
import hashlib
import io
import platform
import resource
import shutil
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path[:0] = [str(HERE), str(ROOT / "scripts"), str(ROOT / "src")]

import browse  # noqa: E402
from measure_browser import Lag, say, used_mb  # noqa: E402

WORK = ROOT / "bin" / "light-browser-test"
SHA256 = "46f6d9e0340a00e091b07b34000ad88fcc647e39f65302b74bbfb3603e96f378"
DOWNLOAD_URL = (
    "https://files.pythonhosted.org/packages/1f/46/"
    "9e38d94a42f3f257663f1d55bb795bf0b551d9ab0fd54b53bc515aeb9492/"
    "quickjs_ng-0.18.0.2-cp310-abi3-"
    "manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl"
)
PAGES = (
    ("最簡單的網頁", "https://example.com/"),
    ("氣象署縣市預報", "https://www.cwa.gov.tw/V8/C/W/County/County.html?CID=66"),
    ("中華郵政", "https://www.post.gov.tw/post/internet/index.jsp"),
    ("維基百科長文", "https://zh.wikipedia.org/wiki/%E8%87%BA%E7%81%A3"),
    ("Hahow 課程列表", "https://hahow.in/courses"),
    ("PChome 首頁", "https://24h.pchome.com.tw/"),
)
browse.KILL_MB = 300
"""主機總共只有 512 MB，超過這個就結束裡面的行程。"""


def install() -> None:
    """SHA256 不符就丟出錯誤，不會解壓縮。"""
    with urllib.request.urlopen(DOWNLOAD_URL, timeout=60) as response:
        data = response.read()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise RuntimeError("下載的檔案和預期的 SHA256 不符，沒有使用")
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        package.extractall(WORK)


def peak_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * browse.UNIT / 1024 / 1024


async def measure(name: str, url: str, python: str, libs: str) -> None:
    lag = Lag()
    lag.start()
    page = await browse.browse(python, url, libs=libs)
    say(
        f"{name}｜{page['before']} → {len(page['text'])} 字｜{page['seconds']:.1f} 秒"
        f"｜CPU {page.get('cpu', 0):.1f} 秒｜記憶體 {page['peak']:.0f} MB"
        f"（自己配置 {page.get('own', 0):.0f} MB）｜外面的行程最高 {peak_mb():.0f} MB"
        f"｜其他工作最多卡 {lag.finish():.0f} 毫秒"
    )
    if page["failures"]:
        say(f"　　{'；'.join(page['failures'])[:200]}")


async def run(python: str, libs: str = "") -> None:
    say(f"外面的行程一開始 {peak_mb():.0f} MB")
    for name, url in PAGES:
        await measure(name, url, python, libs)


def main() -> None:
    say(f"系統：{platform.system()} {platform.machine()}，{' '.join(platform.libc_ver())}")
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        # 開發機上只用來確認腳本本身會動：參數是已經裝好引擎的 Python
        if len(sys.argv) == 2:
            asyncio.run(run(sys.argv[1]))
        else:
            say("這支腳本只能在 bot 主機（Linux x86_64）上跑。")
        return
    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir(parents=True)
    try:
        install()
        say(f"引擎裝好了，占 {used_mb(WORK):.0f} MB。開始量，大約一到兩分鐘。")
        asyncio.run(run(sys.executable, str(WORK)))
    except Exception as exc:
        say(f"量測失敗：{type(exc).__name__}：{exc}")
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    say("量完了，暫存檔已經刪除。把上面的結果複製下來，")
    say("再到 Startup 把入口檔名改回 main.py，按 Restart。")
    # 自己結束的話，面板可能當成當機而自動重開，變成一直重量
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
