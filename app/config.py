from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class _ProviderEnvMarker:
    """Metadata marker identifying Settings fields exported via Settings.provider_env."""


_PROVIDER_ENV = _ProviderEnvMarker()
ProviderEnvSecret = Annotated[SecretStr, _PROVIDER_ENV, Field(repr=False)]
ProviderEnvStr = Annotated[str, _PROVIDER_ENV]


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

    # AI (Pydantic AI — provider-agnostic & tiered)
    llm_model: str = Field(
        default="google:gemini-3.8-flash",
        description="Default primary model in <provider>:<model> format",
    )
    llm_fast_model: str = Field(
        default="",
        description="Optional fast-tier model for routing, daily formatting, onboarding parsing, and catalog translation (reuses llm_model when empty)",
    )
    llm_coach_model: str = Field(
        default="",
        description="Optional Coach-specific model (reuses llm_model when empty)",
    )
    llm_fallback_models: str = Field(
        default="google:gemini-3.8-flash,google:gemini-3.5-flash-lite,google:gemini-4-hydrogen",
        description="Comma-separated list of fallback models for 429/quota errors",
    )
    # LLM Provider credentials & endpoints (single source of truth via model_fields metadata)
    gemini_api_key: ProviderEnvSecret = SecretStr("")
    google_api_key: ProviderEnvSecret = SecretStr("")
    openai_api_key: ProviderEnvSecret = SecretStr("")
    openai_base_url: ProviderEnvStr = ""
    anthropic_api_key: ProviderEnvSecret = SecretStr("")
    openrouter_api_key: ProviderEnvSecret = SecretStr("")
    groq_api_key: ProviderEnvSecret = SecretStr("")
    mistral_api_key: ProviderEnvSecret = SecretStr("")
    deepseek_api_key: ProviderEnvSecret = SecretStr("")
    ollama_base_url: ProviderEnvStr = ""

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

    @model_validator(mode="after")
    def _normalize_and_resolve_llm_models(self) -> Settings:
        """Trim configured LLM model IDs and inherit llm_model for empty optional tiers."""
        self.llm_model = self.llm_model.strip()
        if not self.llm_model:
            raise ValueError(
                "LLM_MODEL must be set in <provider>:<model> format (e.g., 'google:gemini-3.8-flash')."
            )
        self.llm_fast_model = self.llm_fast_model.strip() or self.llm_model
        self.llm_coach_model = self.llm_coach_model.strip() or self.llm_model
        return self

    @property
    def fallback_model_list(self) -> list[str]:
        return [m.strip() for m in self.llm_fallback_models.split(",") if m.strip()]

    @classmethod
    def provider_env_keys(cls) -> tuple[str, ...]:
        """Return uppercase environment variable names for all provider-env fields."""
        return tuple(
            field_name.upper()
            for field_name, field_info in cls.model_fields.items()
            if _PROVIDER_ENV in field_info.metadata
        )

    @property
    def provider_env(self) -> dict[str, SecretStr]:
        """Return non-empty configured provider environment variables as a SecretStr map."""
        env: dict[str, SecretStr] = {}
        for field_name, field_info in type(self).model_fields.items():
            if _PROVIDER_ENV not in field_info.metadata:
                continue
            raw_value: SecretStr | str = getattr(self, field_name)
            value = (
                raw_value.get_secret_value() if isinstance(raw_value, SecretStr) else raw_value
            ).strip()
            if value:
                env[field_name.upper()] = SecretStr(value)
        return env


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
