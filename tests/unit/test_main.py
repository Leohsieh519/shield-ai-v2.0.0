import secrets
import tomllib
from pathlib import Path

import pytest

import shield_ai.__main__ as entry
from shield_ai import __version__
from shield_ai.app.settings import Settings

ROOT = Path(__file__).parents[2]


def test_version_matches_pyproject() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert __version__ == pyproject["project"]["version"]


def test_main_loads_settings_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DISCORD_TOKEN", "t")
    monkeypatch.setenv("MASTER_KEY", secrets.token_urlsafe(32))
    received: list[Settings] = []

    async def fake_run(settings: Settings) -> None:
        received.append(settings)

    monkeypatch.setattr(entry, "run", fake_run)
    entry.main()
    assert len(received) == 1
    assert __version__ in capsys.readouterr().out
    assert (tmp_path / "data" / "shield.db").exists()  # 啟動前已執行 migration


def test_main_exits_on_bad_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("MASTER_KEY", raising=False)
    with pytest.raises(SystemExit):
        entry.main()
