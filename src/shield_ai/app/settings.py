"""設定：環境變數 / `.env` + `config/default.yaml` 合併，啟動時驗證。

優先順序（高 → 低）：環境變數 > `.env` > `config/default.yaml` > 這裡的預設值。
金鑰只放 `.env`（主機上是 `/home/container/.env`，docs/09-deployment.md §6），
YAML 只放不敏感的預設值。

各 Phase 的欄位由該 Phase 的 Issue 加入（Phase 1：Agent 與對話記憶）。
"""

import base64
import binascii
from typing import Annotated, Any, Literal, Self

from pydantic import SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

_KEY_BYTES = 32


def decode_key(value: SecretStr) -> bytes:
    """把 MASTER_KEY / BACKUP_KEY（URL-safe base64）轉成 32 bytes 的原始金鑰。"""
    raw = value.get_secret_value()
    return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))


def _check_key(value: SecretStr | None) -> SecretStr | None:
    """MASTER_KEY / BACKUP_KEY 必須是 32 bytes 的 URL-safe base64。

    產生方式：python -c "import secrets; print(secrets.token_urlsafe(32))"
    """
    if value is None:
        return None
    try:
        decoded = decode_key(value)
    except (binascii.Error, ValueError):
        decoded = b""
    if len(decoded) != _KEY_BYTES:
        raise ValueError(
            "必須是 32 bytes 的 URL-safe base64，"
            '請用 python -c "import secrets; print(secrets.token_urlsafe(32))" 產生'
        )
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        yaml_file="config/default.yaml",
        yaml_file_encoding="utf-8",
        # .env 裡有其他 Phase 才用到的金鑰（.env.example），這裡先忽略
        extra="ignore",
        # 從 .env.example 複製來、沒填的 `KEY=` 視為沒設定，而不是空字串
        env_ignore_empty=True,
    )

    # ── 執行環境 ──
    app_env: Literal["development", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # ── Discord ──
    discord_token: SecretStr
    # Owner（02 §1）：逗號分隔的 Discord 使用者 ID；沒填 = Discord App 的擁有者或 Team 成員
    owner_ids: Annotated[list[int], NoDecode] = []
    # 開發時只把指令同步到這個測試伺服器；None = 全域同步
    dev_guild_id: int | None = None

    # ── 儲存 ──
    database_url: str = "sqlite+aiosqlite:///data/shield.db"

    # ── Agent（Phase 1：單一端點；catalog 做好後改在 /admin 設定供應商，05 §2）──
    # 任何 OpenAI 相容端點都可以：DeepSeek 官方、代管開源模型的第三方供應商…
    # 逗號分隔多把金鑰；P1 先用第一把（KeyPool 之後做）。沒填 = 不啟用 Agent，bot 照常上線
    agent_api_keys: SecretStr | None = None
    agent_base_url: str = "https://api.deepseek.com"
    agent_model: str = "deepseek-flash"
    agent_max_input_chars: int = 50_000
    memory_max_turns: int = 10
    memory_max_chars: int = 30_000
    memory_idle_hours: float = 12
    # 價格：USD / 每百萬 token。schedule 是 deepseek 時填尖峰價，離峰自動打 5 折
    # （只有 DeepSeek 官方端點有離峰價）；flat = 不分時段，第三方供應商用這個
    agent_price_input: float = 0.3
    agent_price_cache_hit: float = 0.006
    agent_price_output: float = 1.2
    agent_price_schedule: Literal["flat", "deepseek"] = "flat"
    # web_search 用的 Exa 金鑰；沒填 = 不提供 web_search 工具
    exa_api_key: SecretStr | None = None
    # 內容審查（02 §4.5）：NVIDIA NIM 的安全分類模型，依序是主要模型與備援。
    # 沒填金鑰 = 審查關閉（本機開發用）；APP_ENV=production 且啟用 Agent 時沒填會拒絕啟動。
    # 模型目錄（#65）做好後改由 /admin 的 moderation 角色設定
    nvidia_nim_api_key: SecretStr | None = None
    moderation_base_url: str = "https://integrate.api.nvidia.com/v1"
    moderation_models: list[str] = ["nvidia/llama-3.1-nemotron-safety-guard-8b-v3"]
    # 試用期總量上限（05 §4 模式 A）；「一天」「一個月」以台灣時間計算
    quota_daily_turns_per_user: int = 50
    quota_daily_budget_usd: float = 3.0
    quota_monthly_budget_usd: float = 50.0

    # ── 金鑰（H11）──
    master_key: SecretStr
    backup_key: SecretStr | None = None

    # ── DB 備份（Cloudflare R2）：全部填或全部不填；不填 = 不備份 ──
    backup_r2_account_id: str | None = None
    backup_r2_access_key_id: SecretStr | None = None
    backup_r2_secret_access_key: SecretStr | None = None
    backup_r2_bucket: str | None = None

    @field_validator("owner_ids", mode="before")
    @classmethod
    def _split_ids(cls, value: Any) -> Any:
        """`.env` 裡是 `123,456` 這種逗號分隔的字串。"""
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("master_key", "backup_key")
    @classmethod
    def _validate_key(cls, value: SecretStr | None) -> SecretStr | None:
        return _check_key(value)

    @model_validator(mode="after")
    def _validate_backup(self) -> Self:
        r2 = [
            self.backup_r2_account_id,
            self.backup_r2_access_key_id,
            self.backup_r2_secret_access_key,
            self.backup_r2_bucket,
        ]
        if any(v is not None for v in r2) and not all(v is not None for v in r2):
            raise ValueError("BACKUP_R2_* 必須全部填寫，或全部留空（不備份）")
        if self.backup_enabled and self.backup_key is None:
            raise ValueError("有設定 R2 備份時必須填寫 BACKUP_KEY")
        # 正式環境不能悄悄沒有內容審查（02 §4.3）；沒啟用 Agent 時不需要
        if (
            self.app_env == "production"
            and self.agent_api_key is not None
            and self.nim_api_key is None
        ):
            raise ValueError(
                "APP_ENV=production 啟用 Agent 時必須填寫 NVIDIA_NIM_API_KEY（內容審查）"
            )
        return self

    @property
    def backup_enabled(self) -> bool:
        return self.backup_r2_bucket is not None

    @property
    def agent_api_key(self) -> SecretStr | None:
        """`AGENT_API_KEYS` 的第一把；沒填時是 None。"""
        if self.agent_api_keys is None:
            return None
        first = self.agent_api_keys.get_secret_value().split(",")[0].strip()
        return SecretStr(first) if first else None

    @property
    def nim_api_key(self) -> SecretStr | None:
        """`NVIDIA_NIM_API_KEY` 的第一把；沒填時是 None。"""
        if self.nvidia_nim_api_key is None:
            return None
        first = self.nvidia_nim_api_key.get_secret_value().split(",")[0].strip()
        return SecretStr(first) if first else None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            YamlConfigSettingsSource(settings_cls),
        )


class SettingsError(SystemExit):
    """設定有錯：啟動時立即結束，訊息列出出錯的欄位。"""


def load_settings(**overrides: Any) -> Settings:
    """讀取並驗證設定；有錯就丟出 `SettingsError`（行程以非 0 結束）。

    `overrides` 會蓋過所有來源，給不需要 Discord 的指令列工具用（例如還原備份）。

    錯誤訊息只列欄位與原因，**不含輸入值**，避免把格式錯誤的金鑰印到主控台。
    """
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        lines = []
        for err in exc.errors(include_input=False, include_url=False):
            field = ".".join(str(p) for p in err["loc"]) or "(整體)"
            lines.append(f"  - {field.upper()}：{err['msg']}")
        raise SettingsError("設定錯誤，無法啟動：\n" + "\n".join(lines)) from None
