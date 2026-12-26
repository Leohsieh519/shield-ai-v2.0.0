import secrets
from pathlib import Path

import pytest
import yaml

from shield_ai.app.settings import Settings, SettingsError, load_settings

KEY = secrets.token_urlsafe(32)
ENV_NAMES = [
    "APP_ENV",
    "MAX_DELEGATES",
    "LOG_LEVEL",
    "DISCORD_TOKEN",
    "DEV_GUILD_ID",
    "DATABASE_URL",
    "MASTER_KEY",
    "BACKUP_KEY",
    "BACKUP_R2_ACCOUNT_ID",
    "BACKUP_R2_ACCESS_KEY_ID",
    "BACKUP_R2_SECRET_ACCESS_KEY",
    "BACKUP_R2_BUCKET",
    "EXA_API_KEY",
    "CWA_API_KEY",
    "GOOGLE_API_KEY",
    "OWNER_IDS",
    "CREATOR_ID",
    "CREATOR_NAME",
    "BETA_INVITE_URL",
]


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """在空目錄執行，清掉開發者電腦上可能有的同名環境變數。"""
    monkeypatch.chdir(tmp_path)
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config").mkdir()
    return tmp_path


def _required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISCORD_TOKEN", "discord-token-value")
    monkeypatch.setenv("MASTER_KEY", KEY)


def _yaml(tmp_path: Path, text: str) -> None:
    (tmp_path / "config" / "default.yaml").write_text(text, encoding="utf-8")


def test_missing_required_field_fails_with_field_name() -> None:
    with pytest.raises(SettingsError) as exc:
        load_settings()
    msg = str(exc.value)
    assert "DISCORD_TOKEN" in msg
    assert "MASTER_KEY" in msg
    assert exc.value.code != 0


def test_bad_key_names_field_without_leaking_value(monkeypatch: pytest.MonkeyPatch) -> None:
    _required(monkeypatch)
    monkeypatch.setenv("MASTER_KEY", "too-short-secret-value")
    with pytest.raises(SettingsError) as exc:
        load_settings()
    msg = str(exc.value)
    assert "MASTER_KEY" in msg
    assert "too-short-secret-value" not in msg


def test_bad_type_names_field(monkeypatch: pytest.MonkeyPatch) -> None:
    _required(monkeypatch)
    monkeypatch.setenv("LOG_LEVEL", "LOUD")
    with pytest.raises(SettingsError, match="LOG_LEVEL"):
        load_settings()


def test_yaml_overrides_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _required(monkeypatch)
    _yaml(tmp_path, "log_level: DEBUG\ndatabase_url: sqlite+aiosqlite:///data/test.db\n")
    settings = load_settings()
    assert settings.log_level == "DEBUG"
    assert settings.database_url == "sqlite+aiosqlite:///data/test.db"


def test_env_overrides_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _required(monkeypatch)
    _yaml(tmp_path, "log_level: DEBUG\n")
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    assert load_settings().log_level == "WARNING"


def test_dotenv_is_read_and_empty_values_are_unset(tmp_path: Path) -> None:
    # 從 .env.example 複製、沒填的欄位（`KEY=`）視為沒設定
    (tmp_path / ".env").write_text(
        f"DISCORD_TOKEN=t\nMASTER_KEY={KEY}\nBACKUP_KEY=\nDEV_GUILD_ID=\n"
        "BACKUP_R2_ACCOUNT_ID=\nBACKUP_R2_BUCKET=\nEXA_API_KEY=\nSEARXNG_URL=\n",
        encoding="utf-8",
    )
    settings = load_settings()
    assert settings.discord_token.get_secret_value() == "t"
    assert settings.backup_key is None
    assert settings.dev_guild_id is None
    assert settings.exa_api_key is None and settings.searxng_url is None
    assert not settings.backup_enabled


def test_secrets_hidden_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    _required(monkeypatch)
    monkeypatch.setenv("GOOGLE_API_KEY", "google-key-value")
    settings = load_settings()
    text = repr(settings) + str(settings) + str(settings.model_dump())
    assert "discord-token-value" not in text
    assert KEY not in text
    assert "google-key-value" not in text
    assert settings.google_api_key is not None


def test_partial_r2_config_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _required(monkeypatch)
    monkeypatch.setenv("BACKUP_KEY", secrets.token_urlsafe(32))
    monkeypatch.setenv("BACKUP_R2_BUCKET", "shield-backup")
    with pytest.raises(SettingsError, match="BACKUP_R2_"):
        load_settings()


def test_r2_without_backup_key_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _required(monkeypatch)
    for name in ["ACCOUNT_ID", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET"]:
        monkeypatch.setenv(f"BACKUP_R2_{name}", "x")
    with pytest.raises(SettingsError, match="BACKUP_KEY"):
        load_settings()


def test_full_backup_config(monkeypatch: pytest.MonkeyPatch) -> None:
    _required(monkeypatch)
    monkeypatch.setenv("BACKUP_KEY", secrets.token_urlsafe(32))
    for name in ["ACCOUNT_ID", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET"]:
        monkeypatch.setenv(f"BACKUP_R2_{name}", "x")
    assert load_settings().backup_enabled


def test_repo_default_yaml_is_valid() -> None:
    """repo 的 config/default.yaml 要能通過驗證，而且沒有拼錯的欄位名稱。"""
    repo_yaml = Path(__file__).parents[3] / "config" / "default.yaml"
    data = yaml.safe_load(repo_yaml.read_text(encoding="utf-8"))
    assert set(data) <= set(Settings.model_fields)
    assert data["max_delegates"] == 3
    assert (data["max_searches"], data["max_searches_research"]) == (3, 8)
    Settings(_env_file=None, discord_token="t", master_key=KEY, **data)


def test_owner_ids_comma_separated(monkeypatch: pytest.MonkeyPatch) -> None:
    # 02 §1：Developer 由 OWNER_IDS 指定（#104）
    _required(monkeypatch)
    assert load_settings().owner_ids == []
    monkeypatch.setenv("OWNER_IDS", "111, 222,")
    assert load_settings().owner_ids == [111, 222]


def test_bad_owner_ids_names_field(monkeypatch: pytest.MonkeyPatch) -> None:
    _required(monkeypatch)
    monkeypatch.setenv("OWNER_IDS", "111,abc")
    with pytest.raises(SettingsError) as exc:
        load_settings()
    assert "OWNER_IDS" in str(exc.value) and "abc" not in str(exc.value)


def test_max_delegates_must_be_positive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _required(monkeypatch)
    assert load_settings().max_delegates == 3
    _yaml(tmp_path, "max_delegates: 0")
    with pytest.raises(SettingsError, match="MAX_DELEGATES"):
        load_settings()
