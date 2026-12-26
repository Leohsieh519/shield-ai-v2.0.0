"""Tailscale 啟動測試：用假的執行檔，不連外部網路。"""

import asyncio
import hashlib
import io
import sys
import tarfile
from pathlib import Path

import pytest
from structlog.testing import capture_logs

from shield_ai.app import tailnet

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="主機是 Linux")

DAEMON = """#!{python}
import os, pathlib, signal, sys, time
args = dict(a.split("=", 1) for a in sys.argv[1:] if "=" in a)
here = pathlib.Path(args["--state"]).parent
signal.signal(signal.SIGTERM, lambda *_: ((here / "stopped").touch(), sys.exit(0)))
(here / "daemon_args").write_text(" ".join(sys.argv[1:]))
(here / "daemon_env").write_text(" ".join(os.environ))
pathlib.Path(args["--socket"]).touch()
time.sleep({lives})
"""
LOGIN = """#!{python}
import sys
print("\\nTo authenticate, visit:\\n\\n\\thttps://login.tailscale.com/a/abc\\n", file=sys.stderr)
print("{last}", file=sys.stderr)
sys.exit({code})
"""


def package(path: Path, daemon: str, login: str) -> str:
    """做一個和官方一樣格式的壓縮檔，回傳 SHA256。"""
    with tarfile.open(path, "w:gz") as tar:
        for name, text in (("tailscaled", daemon), ("tailscale", login), ("LICENSE", "x")):
            info = tarfile.TarInfo(f"tailscale_{tailnet.VERSION}_amd64/{name}")
            info.size = len(text.encode())
            tar.addfile(info, io.BytesIO(text.encode()))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lives: float = 60,
    code: int = 0,
    last: str = "Success.",
) -> Path:
    archive = tmp_path / "tailscale.tgz"
    sha = package(
        archive,
        DAEMON.format(python=sys.executable, lives=lives),
        LOGIN.format(python=sys.executable, last=last, code=code),
    )
    monkeypatch.setattr(tailnet, "DOWNLOAD_URL", archive.as_uri())
    monkeypatch.setattr(tailnet, "SHA256", sha)
    monkeypatch.setattr(tailnet, "BIN", tmp_path / "bin")
    monkeypatch.setattr(tailnet, "STATE", tmp_path / "state")
    monkeypatch.setattr(tailnet, "_supported", lambda: True)
    return archive


async def wait_for(logs: list[dict[str, object]], event: str) -> dict[str, object]:
    async with asyncio.timeout(20):
        while True:
            for entry in logs:
                if entry["event"] == event:
                    return entry
            await asyncio.sleep(0.02)


async def test_installs_logs_in_and_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare(tmp_path, monkeypatch)
    monkeypatch.setenv("DISCORD_TOKEN", "secret")
    state = tmp_path / "state"
    with capture_logs() as logs:
        task = asyncio.create_task(tailnet.keep_connected())
        await wait_for(logs, "tailnet_connected")
        task.cancel()
        await asyncio.wait([task])
    login = await wait_for(logs, "tailnet_login_needed")
    assert login["url"] == "https://login.tailscale.com/a/abc"
    args = (state / "daemon_args").read_text()
    assert "--tun=userspace-networking" in args
    assert "--outbound-http-proxy-listen=127.0.0.1:1055" in args
    assert "DISCORD_TOKEN" not in (state / "daemon_env").read_text()
    assert state.stat().st_mode & 0o777 == 0o700
    assert (state / "stopped").exists()  # 關閉 bot 時一起停下來
    assert sorted(p.name for p in (tmp_path / "bin").iterdir()) == [
        "tailscale",
        "tailscaled",
        "version",
    ]


def test_installs_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = prepare(tmp_path, monkeypatch)
    tailnet.install()
    archive.unlink()
    tailnet.install()  # 不再下載


def test_wrong_checksum_is_not_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(tailnet, "SHA256", "0" * 64)
    with pytest.raises(RuntimeError, match="SHA256"):
        tailnet.install()
    assert not (tmp_path / "bin" / "tailscaled").exists()


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"code": 1, "last": "tags not permitted"}, "tailscale up 失敗：tags not permitted"),
        ({"lives": 0}, "tailscaled 結束了（代碼 0）"),
    ],
)
async def test_failures_are_logged_and_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, object], reason: str
) -> None:
    prepare(tmp_path, monkeypatch, **options)  # type: ignore[arg-type]
    monkeypatch.setattr(tailnet, "RETRY_S", 0)
    with capture_logs() as logs:
        task = asyncio.create_task(tailnet.keep_connected())
        assert (await wait_for(logs, "tailnet_failed"))["reason"] == reason
        logs.clear()
        await wait_for(logs, "tailnet_failed")
        task.cancel()
        await asyncio.wait([task])


async def test_other_platforms_do_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(tailnet, "_supported", lambda: False)
    await tailnet.keep_connected()
    assert not (tmp_path / "bin").exists()
