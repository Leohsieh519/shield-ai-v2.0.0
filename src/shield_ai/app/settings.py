"""設定：環境變數 / `.env` + `config/default.yaml` 合併，啟動時驗證。

優先順序（高 → 低）：環境變數 > `.env` > `config/default.yaml` > 這裡的預設值。
金鑰只放 `.env`（主機上是 `/home/container/.env`，docs/09-deployment.md §6），
YAML 只放不敏感的預設值。

各 Phase 的欄位由該 Phase 的 Issue 加入（Phase 1：Agent 與對話記憶）。
"""

import base64
import binascii
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import (
    Field,
    PositiveInt,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

CONFIG_DIR = Path("config")  # 部署時從專案根目錄 /home/container 啟動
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
        yaml_file=CONFIG_DIR / "default.yaml",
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
    # Developer（02 §1）：逗號分隔的 Discord 使用者 ID；沒填 = Discord App 的擁有者或 Team 成員
    owner_ids: Annotated[list[int], NoDecode] = []
    # 創造者的 Discord 使用者 ID：有新的待審內容時私訊他（#598）；沒填 = 不通知
    creator_id: int | None = None
    # 創造者的名稱：被問到是誰做的時回答（#597）；沒填 = 不提創造者
    creator_name: str | None = None
    # 官方 Discord 伺服器的邀請連結：不在內測名單的人使用時，提醒怎麼申請（#645）；沒填 = 不提
    beta_invite_url: str | None = None
    # 開發時只把指令同步到這個測試伺服器；None = 全域同步
    dev_guild_id: int | None = None

    # ── 儲存 ──
    database_url: str = "sqlite+aiosqlite:///data/shield.db"

    # ── Agent ──
    # 模型與供應商在模型目錄（/admin）管理；金鑰依廠商放 `<廠商>_API_KEYS`
    # （providers/vendors.py，#104）
    agent_max_input_chars: int = 50_000
    max_delegates: PositiveInt = 3
    # 一次回答最多搜尋幾次；深入研究（deep-research）另外算（#626）
    max_searches: PositiveInt = 3
    max_searches_research: PositiveInt = 8
    memory_max_turns: int = 10
    memory_max_chars: int = 30_000
    memory_idle_hours: float = 12
    # web_search 的來源（#639）：有 SearXNG 時先用它，Exa 當備用；兩個都沒填 = 不提供 web_search
    searxng_url: SecretStr | None = None
    # 由 bot 啟動 Tailscale，經過它連到 SearXNG（`app/tailnet.py`）；只支援 Linux x86_64 主機
    tailscale_enabled: bool = False
    exa_api_key: SecretStr | None = None
    # 中央氣象署開放資料的金鑰；沒填 = 不提供 cwa_forecast、cwa_observation 工具
    cwa_api_key: SecretStr | None = None
    # ncdr_alerts 連 NCDR 用的 HTTP proxy：`http://[user:pass@]host:port`；沒填 = 不提供 ncdr_alerts
    ncdr_proxy_url: SecretStr | None = None
    # 讀 Google 雲端公開檔案的 API key（只開啟 Drive API，12 §3）；沒填 = 雲端連結當一般連結抓
    google_api_key: SecretStr | None = None
    # 速率限制設成 0 = 不限制；預算 0 = 停止服務
    # 速率限制：每分鐘最多幾個請求（02 §3.4）；可以在 /admin 針對個別對象覆寫
    quota_user_rate_per_minute: int = 5
    quota_channel_rate_per_minute: int = 20
    quota_guild_rate_per_minute: int = 60
    # 總量上限（05 §4 模式 A）；「一天」「一個月」以台灣時間計算
    quota_daily_budget_usd: float = 3.0
    quota_monthly_budget_usd: float = 50.0
    # 正式計費時，搜尋與生圖（含改圖）每次另外扣幾點（05 §4、#584）；0 = 不扣
    tool_points_search: float = 0.1
    tool_points_image: float = 1.0
    # 每人最多幾個提醒、幾個排程，每天自動執行幾次排程（F15、#586）；0 = 不限制，試用期也適用
    proactive_max_reminders: int = 20
    proactive_max_schedules: int = 5
    proactive_daily_runs: int = 10
    proactive_watch_minutes: int = Field(default=30, ge=10)  # 監看最短幾分鐘一次
    # 功能旗標與工具開關的預設（02 §2 最上層）：`tools.image_gen: false` 這種格式；
    # 沒列出的 key 預設開啟。執行期的全域 / 伺服器 / 頻道 / 使用者設定存在 DB 的 `flags`
    flags: dict[str, bool] = {}
    # 審查的違規分級（02 §4.4、#138）：使用者輸入被擋下算一次，到門檻自動冷卻
    moderation_strike_limit_24h: int = 3
    moderation_cooldown_minutes: int = 60
    moderation_strike_limit_7d: int = 6
    moderation_long_cooldown_hours: int = 24
    # 被擋下內容的加密原文片段保留幾天（事件本身永久保留）
    moderation_excerpt_days: int = 30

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
        return self

    @property
    def backup_enabled(self) -> bool:
        return self.backup_r2_bucket is not None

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
