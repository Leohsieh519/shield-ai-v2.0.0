"""讓 bot 主機連到私人網路（Tailscale），`web_search` 才連得到自架的 SearXNG（#639）。

- 主機沒有 root，也只會執行 `main.py`，所以由 bot 在背景啟動 tailscaled（userspace 模式）。
- 只當客戶端：不接受別的裝置連進來；對外的 HTTP proxy 只聽 127.0.0.1。
- 第一次啟動會在日誌印出登入網址，由管理員打開授權；身分存在 `data/tailscale/`，重啟後不用再登入。
- 任何失敗都只記錄，過一陣子再試：這段時間搜尋改用 Exa，bot 照常運作。
"""

import asyncio
import hashlib
import os
import platform
import shutil
import sys
import tarfile
import urllib.request
from asyncio.subprocess import PIPE, STDOUT
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

VERSION = "1.106.6"
SHA256 = "c5913f5e0ffe507759df6bdc318c6668b808dd798dd48ccdb085403c3b702eb7"
DOWNLOAD_URL = f"https://pkgs.tailscale.com/stable/tailscale_{VERSION}_amd64.tgz"
PROGRAMS = ("tailscale", "tailscaled")
PROXY = "127.0.0.1:1055"
PROXY_URL = f"http://{PROXY}"

# bin/ 和 data/ 都在 .gitignore，git pull 不會動到
BIN = Path("bin/tailscale").absolute()
STATE = Path("data/tailscale").absolute()

START_TIMEOUT_S = 30
RETRY_S = 300


async def keep_connected() -> None:
    """背景任務：一直保持連線。"""
    if not _supported():
        log.warning("tailnet_unsupported", platform=sys.platform, machine=platform.machine())
        return
    while True:
        try:
            await asyncio.to_thread(install)
            await _connect(await asyncio.to_thread(_prepare_state))
        except Exception as exc:
            log.warning("tailnet_failed", error=type(exc).__name__, reason=str(exc))
        await asyncio.sleep(RETRY_S)


def _supported() -> bool:
    return (sys.platform, platform.machine()) == ("linux", "x86_64")


def install() -> None:
    """下載官方的執行檔，SHA256 對了才解壓縮；已經有這個版本就不動。"""
    installed = BIN / "version"
    if installed.exists() and installed.read_text(encoding="utf-8") == VERSION:
        return
    shutil.rmtree(BIN, ignore_errors=True)
    BIN.mkdir(parents=True)
    archive = BIN / "download.tgz"
    with urllib.request.urlopen(DOWNLOAD_URL, timeout=120) as response, archive.open("wb") as file:
        shutil.copyfileobj(response, file)
    with archive.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != SHA256:
            raise RuntimeError("下載的 Tailscale 和預期的 SHA256 不符")
    with tarfile.open(archive) as package:
        for name in PROGRAMS:
            source = package.extractfile(f"tailscale_{VERSION}_amd64/{name}")
            assert source is not None
            with source, (BIN / name).open("wb") as target:
                shutil.copyfileobj(source, target)
            (BIN / name).chmod(0o700)
    archive.unlink()
    installed.write_text(VERSION, encoding="utf-8")
    log.info("tailnet_installed", version=VERSION)


def _prepare_state() -> Path:
    """建立放身分的資料夾，回傳控制用的 socket 的位置。"""
    STATE.mkdir(parents=True, exist_ok=True)
    STATE.chmod(0o700)
    socket = STATE / "tailscaled.sock"
    socket.unlink(missing_ok=True)
    return socket


async def _connect(socket: Path) -> None:
    """啟動 tailscaled 並登入，直到它結束。"""
    with (STATE / "tailscaled.log").open("wb") as output:
        daemon = await asyncio.create_subprocess_exec(
            BIN / "tailscaled",
            "--tun=userspace-networking",
            f"--state={STATE / 'tailscaled.state'}",
            f"--socket={socket}",
            "--port=0",
            f"--outbound-http-proxy-listen={PROXY}",
            "--no-logs-no-support",
            stdout=output,
            stderr=STDOUT,
            env=_env(),
        )
    try:
        async with asyncio.timeout(START_TIMEOUT_S):
            # 沒有事件可以等，只能看檔案出現了沒
            while not socket.exists():  # noqa: ASYNC110, ASYNC240
                await asyncio.sleep(0.2)
        await _log_in(socket)
        raise RuntimeError(f"tailscaled 結束了（代碼 {await daemon.wait()}）")
    finally:
        await _stop(daemon)


async def _log_in(socket: Path) -> None:
    """已經登入過的裝置會直接連上。"""
    command = await asyncio.create_subprocess_exec(
        BIN / "tailscale",
        f"--socket={socket}",
        "up",
        "--hostname=shield-bot",
        "--advertise-tags=tag:shield-bot",
        "--accept-dns=false",
        "--accept-routes=false",
        "--shields-up",
        "--timeout=30m",
        stdout=PIPE,
        stderr=STDOUT,
        env=_env(),
    )
    assert command.stdout is not None
    last = ""
    try:
        async for raw in command.stdout:
            line = raw.decode(errors="replace").strip()
            if line.startswith("https://login.tailscale.com/"):
                log.warning("tailnet_login_needed", url=line)
            last = line or last
        if await command.wait() != 0:
            raise RuntimeError(f"tailscale up 失敗：{last}")
    finally:
        await _stop(command)
    log.info("tailnet_connected")


def _env() -> dict[str, str]:
    """不把 bot 的環境變數（可能有金鑰）交給子行程。"""
    return {"PATH": os.defpath, "HOME": str(STATE)}


async def _stop(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    process.terminate()
    try:
        async with asyncio.timeout(5):
            await process.wait()
    except TimeoutError:
        process.kill()
        await process.wait()
