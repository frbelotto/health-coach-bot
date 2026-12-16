from functools import lru_cache
from pathlib import Path
from typing import Annotated

from cryptography.fernet import Fernet
from pydantic import AfterValidator, Field, SecretStr, StringConstraints
from pydantic_settings import BaseSettings, SettingsConfigDict


def _strip_non_empty_secret(value: SecretStr) -> SecretStr:
    cleaned = value.get_secret_value().strip()
    if not cleaned:
        raise ValueError("Must not be empty.")
    return SecretStr(cleaned)


def _validate_fernet_key(value: SecretStr) -> SecretStr:
    cleaned = value.get_secret_value().strip()
    if not cleaned:
        raise ValueError("TOKEN_ENCRYPTION_KEY is required and must be a valid Fernet key.")
    try:
        Fernet(cleaned.encode("utf-8"))
    except (ValueError, TypeError):
        raise ValueError(
            "TOKEN_ENCRYPTION_KEY is invalid; generate one with Fernet.generate_key()."
        ) from None
    return SecretStr(cleaned)


NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
NonEmptySecretStr = Annotated[SecretStr, AfterValidator(_strip_non_empty_secret)]
FernetKey = Annotated[SecretStr, AfterValidator(_validate_fernet_key)]


class Settings(BaseSettings):
    """Centralized application settings loaded via .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
        frozen=True,
    )

    # Telegram
    telegram_bot_token: NonEmptySecretStr = Field(
        description="Bot token generated via @BotFather",
    )
    admin_telegram_user_id: int = Field(
        gt=0,
        description="Numeric Telegram ID of the bot administrator",
    )

    # Google Cloud OAuth 2.0 (Google Health API v4)
    google_client_id: NonEmptyStr = Field(
        description="Google Cloud OAuth 2.0 Web Client ID",
    )
    google_client_secret: NonEmptySecretStr = Field(
        description="Google Cloud OAuth 2.0 Web Client Secret",
    )
    google_redirect_uri: str = Field(default="http://127.0.0.1:8080/oauth/callback")

    # Security & Persistence
    token_encryption_key: FernetKey = Field(
        description="Mandatory Fernet key to encrypt OAuth tokens and BYOK API keys at rest in SQLite",
    )
    database_path: Path = Field(default=Path("data/health_coach.db"))
    media_cache_dir: Path = Field(default=Path("data/media_cache"))
    i18n_locales_dir: Path = Field(default=Path("locales"))

    # Local OAuth Server
    oauth_host: str = Field(default="127.0.0.1")
    oauth_port: int = Field(default=8080, ge=1, le=65535)

    # Scheduling & Multi-user Invites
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
    undo_retention_days: int = Field(
        default=7,
        ge=1,
        le=90,
        description="Retention window in days for logged_entries supporting the post-save Undo button",
    )
    coach_history_limit: int = Field(default=14, ge=2, le=40)

    # Barcode & Open Food Facts
    openfoodfacts_user_agent: str = Field(
        default="MiniHealthCoach/0.1 (https://github.com/frbelotto/health-coach-bot)",
        description="User-Agent header sent to Open Food Facts API v2",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
