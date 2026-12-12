from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Centralized application settings loaded via .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    # Telegram
    telegram_bot_token: SecretStr = Field(
        default=SecretStr(""),
        description="Bot token generated via @BotFather",
    )
    admin_telegram_user_id: int = Field(
        default=0,
        description="Numeric Telegram ID of the bot administrator",
    )

    # Google Cloud OAuth 2.0 (Google Health API v4)
    google_client_id: str = Field(default="")
    google_client_secret: SecretStr = Field(default=SecretStr(""))
    google_redirect_uri: str = Field(default="http://127.0.0.1:8080/oauth/callback")

    # Security & Persistence
    token_encryption_key: SecretStr = Field(
        default=SecretStr(""),
        description="Mandatory Fernet key to encrypt OAuth tokens and BYOK API keys at rest in SQLite",
    )
    database_path: Path = Field(default=Path("data/health_coach.db"))
    media_cache_dir: Path = Field(default=Path("data/media_cache"))
    i18n_config_dir: Path = Field(default=Path("data/i18n"))
    i18n_locales_dir: Path = Field(default=Path("data/i18n/locales"))

    # Local OAuth Server
    oauth_host: str = Field(default="127.0.0.1")
    oauth_port: int = Field(default=8080)
    public_base_url: str = Field(default="http://127.0.0.1:8080")

    # Scheduling & Multi-user Invites
    weekly_summary_day_of_week: int = Field(default=6, ge=0, le=6)
    weekly_summary_hour: int = Field(default=20, ge=0, le=23)
    weekly_summary_minute: int = Field(default=0, ge=0, le=59)
    oauth_testing_expiry_alert: bool = Field(
        default=False,
        description="Enable 6-day OAuth expiry reminders (only needed in Google Cloud Testing mode)",
    )
    invite_ttl_days: int = Field(
        default=7,
        ge=1,
        le=30,
        description="Validity window in days for single-use /invite links",
    )
    max_users: int = Field(
        default=100,
        ge=1,
        le=100,
        description="Hard cap on active users (Google Health API unverified 100-user limit)",
    )

    draft_ttl_minutes: int = Field(default=30, ge=5, le=180)
    coach_history_limit: int = Field(default=14, ge=2, le=40)

    # Barcode & Open Food Facts
    openfoodfacts_user_agent: str = Field(
        default="MiniHealthCoach/0.1 (https://github.com/frbelotto/health-coach-bot)",
        description="User-Agent header sent to Open Food Facts API v2",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
