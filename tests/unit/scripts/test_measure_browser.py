"""瀏覽器量測腳本（#707）：用假的執行檔，不下載、不連網。"""

import hashlib
import importlib.util
import sys
import tarfile
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).parents[3] / "scripts" / "measure_browser.py"

if sys.platform == "win32":
    pytest.skip("腳本只在 Linux 主機上跑", allow_module_level=True)


@pytest.fixture
def script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("measure_browser", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(module, "WORK", work)
    return module


def fake_browser(script: ModuleType, body: str) -> None:
    program = script.WORK / "obscura"
    program.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    program.chmod(0o700)


def package(folder: Path) -> tuple[str, str]:
    for name in ("obscura", "obscura-worker", "README.md"):
        (folder / name).write_text(name, encoding="utf-8")
    archive = folder / "package.tar.gz"
    with tarfile.open(archive, "w:gz") as target:
        for name in ("obscura", "obscura-worker", "README.md"):
            target.add(folder / name, f"obscura-linux/{name}")
    return archive.as_uri(), hashlib.sha256(archive.read_bytes()).hexdigest()


def test_install_extracts_only_the_programs(script: ModuleType, tmp_path: Path) -> None:
    url, sha256 = package(tmp_path)

    script.install(url, sha256)

    assert sorted(path.name for path in script.WORK.iterdir()) == ["obscura", "obscura-worker"]
    assert (script.WORK / "obscura").stat().st_mode & 0o100


def test_install_refuses_an_unexpected_file(script: ModuleType, tmp_path: Path) -> None:
    url, _ = package(tmp_path)

    with pytest.raises(RuntimeError, match="SHA256"):
        script.install(url, "0" * 64)

    assert not (script.WORK / "obscura").stat().st_mode & 0o100


def test_measure_counts_text_and_hides_secrets(
    script: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACCESS_TOKEN", "secret")
    fake_browser(script, 'while [ "$1" != "--output" ]; do shift; done; env > "$2"; sleep 0.3')

    result = script.measure("測試", "https://example.com/")

    assert result.outcome == "成功"
    text = (script.WORK / "page.txt").read_text(encoding="utf-8")
    assert result.size == len(text) > 0
    assert "secret" not in text
    if sys.platform == "linux":
        assert result.memory.total_mb > 0


def test_measure_reports_a_failure(script: ModuleType) -> None:
    fake_browser(script, "echo page crashed >&2; exit 3")

    result = script.measure("測試", "https://example.com/", screenshot=True)

    assert result.outcome == "代碼 3：page crashed"
    assert result.size == 0


def test_measure_stops_a_slow_page(script: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(script, "PAGE_TIMEOUT_S", 0.3)
    fake_browser(script, "sleep 30 & sleep 30")

    result = script.measure("測試", "https://example.com/")

    assert "中止" in result.outcome
    assert result.seconds < 5


def test_measure_stops_when_memory_is_too_high(
    script: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(script, "group_memory", lambda group: script.Memory(400, 300))
    fake_browser(script, "sleep 30")

    result = script.measure("測試", "https://example.com/")

    assert result.outcome == "超過 380 MB，中止"
    assert result.memory == (400, 300)


def test_group_memory_adds_up_the_same_group(script: ModuleType, tmp_path: Path) -> None:
    for pid, group, rss in ((10, 10, 2048), (11, 10, 1024), (12, 12, 9999)):
        folder = tmp_path / "proc" / str(pid)
        folder.mkdir(parents=True)
        (folder / "stat").write_text(f"{pid} (a b) c) S 1 {group} {group} 0", encoding="utf-8")
        (folder / "status").write_text(
            f"VmRSS:\t{rss} kB\nRssAnon:\t{rss // 2} kB\n", encoding="utf-8"
        )

    assert script.group_memory(10, tmp_path / "proc") == (3.0, 1.5)


def test_an_unfinished_run_is_cleaned_up_instead_of_repeated(
    script: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(script.platform, "system", lambda: "Linux")
    monkeypatch.setattr(script.platform, "machine", lambda: "x86_64")

    script.run()

    assert not script.WORK.exists()
    assert "上一次沒有跑完" in capsys.readouterr().out
