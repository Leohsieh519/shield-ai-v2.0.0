"""在 bot 主機上量瀏覽器（Obscura）跑不跑得動（#707）。只手動執行，不影響 bot 的功能。

用法（主機是 Pterodactyl 面板，沒有終端機，也只能跑一個程式）：
1. 面板 Startup 的入口檔名從 `main.py` 改成 `scripts/measure_browser.py`，按 Restart。
2. 等主控台印出「量完了」，把結果複製下來。
3. 入口檔名改回 `main.py`，按 Restart。

量的時候 bot 是離線的。瀏覽器程式約 150 MB，放在 `bin/`（不進版控），量完就刪除。
"""

import contextlib
import hashlib
import os
import platform
import resource
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import NamedTuple

VERSION = "v0.3.0"
SHA256 = "ec768f4ebe0148c32985e62114397a86974691e9f0364d14b24057aab4df1bdd"
DOWNLOAD_URL = (
    f"https://github.com/h4ckf0r0day/obscura/releases/download/{VERSION}/"
    "obscura-x86_64-linux.tar.gz"
)
PROGRAMS = ("obscura", "obscura-worker")

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "bin" / "browser-test"

MB = 1024 * 1024
DISK_LIMIT_MB = 512
NEEDED_MB = 170
"""兩個執行檔約 150 MB，加上截圖與暫存檔。"""
KILL_MB = 380
"""瀏覽器超過這個記憶體就結束它，不要讓整台主機被強制關閉。"""
PAGE_TIMEOUT_S = 60
TICK_S = 0.05

PAGES = (
    ("最簡單的網頁", "https://example.com/"),
    ("氣象署縣市預報", "https://www.cwa.gov.tw/V8/C/W/County/County.html?CID=66"),
    ("PChome 首頁", "https://24h.pchome.com.tw/"),
    ("高鐵", "https://www.thsrc.com.tw/"),
    ("證交所", "https://www.twse.com.tw/zh/index.html"),
    ("維基百科長文", "https://zh.wikipedia.org/wiki/%E8%87%BA%E7%81%A3"),
    ("YouTube 首頁", "https://www.youtube.com/"),
)
SCREENSHOTS = PAGES[1:4]


class Memory(NamedTuple):
    total_mb: float
    """含執行檔對應到記憶體的部分；系統吃緊時這部分可以收回。"""
    own_mb: float
    """程式自己配置、收不回來的部分；太高會讓主機被強制關閉。"""


class Result(NamedTuple):
    name: str
    outcome: str
    seconds: float
    cpu_s: float
    memory: Memory
    lag_ms: float
    """同時在跑的計時器最多晚了多久，等於 bot 會卡住多久。"""
    size: int


class Lag(threading.Thread):
    """每 50 毫秒醒來一次，記錄最多晚了多久。"""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self._stopped = threading.Event()
        self.worst_ms = 0.0

    def run(self) -> None:
        while not self._stopped.is_set():
            before = time.monotonic()
            time.sleep(TICK_S)
            self.worst_ms = max(self.worst_ms, (time.monotonic() - before - TICK_S) * 1000)

    def finish(self) -> float:
        self._stopped.set()
        self.join()
        return self.worst_ms


class _Hashed:
    """邊讀邊算 SHA256，不用先把壓縮檔存到磁碟。"""

    def __init__(self, source) -> None:
        self._source = source
        self.sha256 = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        data = self._source.read(size)
        self.sha256.update(data)
        return data


def install(url: str = DOWNLOAD_URL, sha256: str = SHA256) -> None:
    """下載並解壓縮；SHA256 不符就丟出錯誤，呼叫端會刪掉整個資料夾，不會執行。"""
    with urllib.request.urlopen(url, timeout=120) as response:
        source = _Hashed(response)
        with tarfile.open(fileobj=source, mode="r|gz") as package:
            for member in package:
                name = Path(member.name).name
                if not member.isfile() or name not in PROGRAMS:
                    continue
                content = package.extractfile(member)
                assert content is not None
                with content, (WORK / name).open("wb") as target:
                    shutil.copyfileobj(content, target)
        while source.read(MB):
            pass
    if source.sha256.hexdigest() != sha256:
        raise RuntimeError("下載的檔案和預期的 SHA256 不符，沒有執行")
    for name in PROGRAMS:
        (WORK / name).chmod(0o700)


def used_mb(folder: Path) -> float:
    """資料夾實際占用的磁碟空間（主機的額度是照這個算，`disk_usage` 看到的是整台機器）。"""
    total = 0
    for path, _, files in os.walk(folder):
        for name in files:
            try:
                total += (Path(path) / name).lstat().st_blocks * 512
            except FileNotFoundError:
                continue
    return total / MB


def group_memory(group: int, proc: Path = Path("/proc")) -> Memory:
    """同一個行程群組（瀏覽器和它開的子行程）現在用的記憶體。"""
    total = own = 0
    for folder in proc.glob("[0-9]*"):
        try:
            # 第 2 欄是括號包住的程式名稱，可能有空白，所以從右括號之後開始數
            fields = (folder / "stat").read_text().rpartition(")")[2].split()
            if int(fields[2]) != group:
                continue
            for line in (folder / "status").read_text().splitlines():
                key, _, value = line.partition(":")
                if key == "VmRSS":
                    total += int(value.split()[0])
                elif key == "RssAnon":
                    own += int(value.split()[0])
        except (FileNotFoundError, ProcessLookupError):
            continue  # 剛好結束了
    return Memory(total / 1024, own / 1024)


def _environment() -> dict[str, str]:
    """只給必要的環境變數：面板的環境裡有 GitHub 的 token。"""
    return {"PATH": "/usr/bin:/bin", "HOME": str(WORK), "TMPDIR": str(WORK), "LANG": "C.UTF-8"}


def _child_cpu_s() -> float:
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def measure(name: str, url: str, screenshot: bool = False) -> Result:
    """開一個網頁，直到結束、逾時或記憶體超過上限。"""
    output = WORK / ("page.png" if screenshot else "page.txt")
    output.unlink(missing_ok=True)
    wanted = ["--screenshot", output] if screenshot else ["--dump", "text", "--output", output]
    command = [WORK / "obscura", "fetch", url, "--quiet", "--timeout", "40", *wanted]
    cpu = _child_cpu_s()
    lag = Lag()
    lag.start()
    started = time.monotonic()
    peak = Memory(0, 0)
    outcome = ""
    with (WORK / "log.txt").open("w+b") as log:
        browser = subprocess.Popen(
            command,
            cwd=WORK,
            env=_environment(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            while browser.poll() is None and not outcome:
                now = group_memory(browser.pid)
                peak = Memory(max(peak.total_mb, now.total_mb), max(peak.own_mb, now.own_mb))
                if now.total_mb > KILL_MB:
                    outcome = f"超過 {KILL_MB} MB，中止"
                elif time.monotonic() - started > PAGE_TIMEOUT_S:
                    outcome = f"超過 {PAGE_TIMEOUT_S} 秒，中止"
                time.sleep(0.1)
        finally:
            _end_group(browser)
        seconds = time.monotonic() - started
        log.seek(0)
        said = log.read().decode("utf-8", "replace").split()
    size = 0
    if output.exists():
        size = output.stat().st_size if screenshot else len(output.read_text("utf-8", "replace"))
    if not outcome:
        reason = " ".join(said)[-200:]
        outcome = "成功" if browser.returncode == 0 else f"代碼 {browser.returncode}：{reason}"
    return Result(name, outcome, seconds, _child_cpu_s() - cpu, peak, lag.finish(), size)


def _end_group(browser: subprocess.Popen) -> None:
    """連同它開的子行程一起結束。"""
    # 已經全部結束時會丟出錯誤（macOS 是 PermissionError）
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(browser.pid, signal.SIGKILL)
    browser.wait()


def describe(result: Result, unit: str) -> str:
    return (
        f"{result.name}｜{result.outcome}｜{result.seconds:.1f} 秒｜CPU {result.cpu_s:.1f} 秒"
        f"｜記憶體 {result.memory.total_mb:.0f} MB（自己配置 {result.memory.own_mb:.0f} MB）"
        f"｜其他工作最多卡 {result.lag_ms:.0f} 毫秒｜{result.size} {unit}"
    )


def run() -> None:
    say(f"系統：{platform.system()} {platform.machine()}，{' '.join(platform.libc_ver())}")
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        say("這支腳本只能在 bot 主機（Linux x86_64）上跑。")
        return
    if WORK.exists():
        shutil.rmtree(WORK)
        say("上一次沒有跑完（可能是記憶體不夠被強制關閉），已經清掉暫存檔。")
        say("要重量的話，再按一次 Restart。")
        return
    used = used_mb(ROOT)
    say(f"磁碟：目前用了 {used:.0f} MB（上限 {DISK_LIMIT_MB} MB），瀏覽器要約 {NEEDED_MB} MB")
    if used + NEEDED_MB > DISK_LIMIT_MB:
        say("磁碟空間不夠，沒有下載。")
        return
    WORK.mkdir(parents=True)
    try:
        say(f"下載 Obscura {VERSION}（約 70 MB）…")
        install()
        say(f"裝好了，占 {used_mb(WORK):.0f} MB。開始量，大約需要幾分鐘。")
        idle = Lag()
        idle.start()
        time.sleep(5)
        say(f"什麼都沒跑的時候，其他工作最多卡 {idle.finish():.0f} 毫秒")
        say("── 讀文字 ──")
        for name, url in PAGES:
            say(describe(measure(name, url), "字"))
        say("── 截圖 ──")
        for name, url in SCREENSHOTS:
            say(describe(measure(name, url, screenshot=True), "bytes"))
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    say("量完了，暫存檔已經刪除。")


def say(text: str) -> None:
    print(text, flush=True)


def main() -> None:
    try:
        run()
    except Exception as exc:
        say(f"量測失敗：{type(exc).__name__}：{exc}")
    say("把上面的結果複製下來，再到 Startup 把入口檔名改回 main.py，按 Restart。")
    # 自己結束的話，面板可能當成當機而自動重開，變成一直重量
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
