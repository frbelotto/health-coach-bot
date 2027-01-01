from functools import lru_cache
from pathlib import Path
from typing import Annotated
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from pydantic import AfterValidator, Field, SecretStr, StringConstraints
from pydantic_settings import BaseSettings, SettingsConfigDict

from app import __version__


def _strip_non_empty_secret(value: SecretStr) -> SecretStr:
    cleaned = value.get_secret_value().strip()
    if not cleaned:
        raise ValueError("Must not be empty.")
    return SecretStr(cleaned)


def _strip_optional_secret(value: SecretStr | None) -> SecretStr | None:
    if value is None:
        return None
    cleaned = value.get_secret_value().strip()
    return SecretStr(cleaned) if cleaned else None


def _validate_fernet_key(value: SecretStr) -> SecretStr:
    cleaned = value.get_secret_value().strip()
    if not cleaned:
        raise ValueError("TOKEN_ENCRYPTION_KEY is required and must be a valid Fernet key.")
    try:
        Fernet(cleaned.encode("utf-8"))
    except ValueError, TypeError:
        raise ValueError(
            "TOKEN_ENCRYPTION_KEY is invalid; generate one with Fernet.generate_key()."
        ) from None
    return SecretStr(cleaned)


def _validate_google_redirect_uri(value: str) -> str:
    """Validate that ``GOOGLE_REDIRECT_URI`` is a well-formed HTTP(S) callback URL.

    Intent:
        Fail fast on misconfigured or empty redirect URIs during startup rather
        than waiting until a user taps ``/auth``.

    Constraints:
        - Must be non-empty without internal whitespace.
        - Must use ``https://`` unless targeting a loopback host
          (``localhost``, ``127.0.0.1``, ``::1``).
    """
    cleaned = value.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError("GOOGLE_REDIRECT_URI must be a non-empty URL without whitespace.")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("GOOGLE_REDIRECT_URI must be a valid http(s) URL with a host.")
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("GOOGLE_REDIRECT_URI must use https:// for non-loopback hosts.")
    return cleaned


def _validate_user_agent(value: str) -> str:
    """Validate that ``OPENFOODFACTS_USER_AGENT`` is a single non-empty header line.

    Constraints:
        - Must not be empty or contain CR/LF control characters.
    """
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("OPENFOODFACTS_USER_AGENT must not be empty.")
    if "\r" in cleaned or "\n" in cleaned:
        raise ValueError("OPENFOODFACTS_USER_AGENT must not contain CR/LF characters.")
    return cleaned


NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
NonEmptySecretStr = Annotated[SecretStr, AfterValidator(_strip_non_empty_secret)]
OptionalSecretStr = Annotated[SecretStr | None, AfterValidator(_strip_optional_secret)]
FernetKey = Annotated[SecretStr, AfterValidator(_validate_fernet_key)]
RedirectUriStr = Annotated[str, AfterValidator(_validate_google_redirect_uri)]
UserAgentStr = Annotated[str, AfterValidator(_validate_user_agent)]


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
    google_redirect_uri: RedirectUriStr = Field(default="http://127.0.0.1:8080/oauth/callback")

    # Security & Persistence
    token_encryption_key: FernetKey = Field(
        description="Mandatory Fernet key to encrypt OAuth tokens and BYOK API keys at rest in SQLite",
    )
    database_path: Path = Field(default=Path("data/health_coach.db"))
    i18n_locales_dir: Path = Field(default=Path("locales"))

    # Local OAuth Server
    oauth_host: NonEmptyStr = Field(default="127.0.0.1")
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

    draft_ttl_minutes: int = Field(
        default=1440,
        ge=5,
        le=10080,
        description="Expiration window in minutes for unconfirmed meal drafts before periodic cleanup",
    )
    draft_auto_refine_minutes: int = Field(
        default=30,
        ge=1,
        le=180,
        description="Window in minutes during which free-form text/voice messages automatically refine the latest active meal draft",
    )
    undo_retention_days: int = Field(
        default=7,
        ge=1,
        le=90,
        description="Retention window in days for logged_entries supporting the post-save Undo button",
    )
    coach_history_limit: int = Field(default=14, ge=2, le=40)

    # Barcode & Open Food Facts
    openfoodfacts_user_agent: UserAgentStr = Field(
        default=f"MiniHealthCoach/{__version__} (https://github.com/frbelotto/health-coach-bot)",
        description="User-Agent header sent to Open Food Facts API v2",
    )

    # Telemetry, Alerts, Feedback & Optional Logfire Observability
    telemetry_retention_days: int = Field(
        default=90,
        ge=7,
        le=365,
        description="Retention window in days for metadata-only telemetry_events rows",
    )
    admin_alerts_enabled: bool = Field(
        default=True,
        description="Enable proactive Telegram alerts to admin on startup and critical errors",
    )
    admin_alert_cooldown_seconds: int = Field(
        default=300,
        ge=30,
        le=3600,
        description="Per-signature cooldown window in seconds for critical admin alerts",
    )
    feedback_cooldown_seconds: int = Field(
        default=300,
        ge=0,
        le=3600,
        description="Per-user cooldown in seconds between confirmed /feedback submissions",
    )
    logfire_token: OptionalSecretStr = Field(
        default=None,
        description="Optional Pydantic Logfire token; leaves external tracing completely inert when unset",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
