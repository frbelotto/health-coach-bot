from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import Field, SecretStr, model_validator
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
    allowed_telegram_user_id: int = Field(
        default=0,
        description="Numeric Telegram ID of the single authorized user",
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
    provider_env: dict[str, SecretStr] = Field(
        default_factory=dict,
        repr=False,
        description="Extra provider environment variables loaded from .env without python-dotenv",
    )

    # Google Cloud OAuth 2.0 (Google Health API v4)
    google_client_id: str = Field(default="")
    google_client_secret: SecretStr = Field(default=SecretStr(""))
    google_redirect_uri: str = Field(default="http://127.0.0.1:8080/oauth/callback")

    # Security & Persistence
    token_encryption_key: SecretStr = Field(
        default=SecretStr(""),
        description="Optional Fernet key to encrypt refresh_token at rest in SQLite",
    )
    database_path: Path = Field(default=Path("data/health_coach.db"))
    media_cache_dir: Path = Field(default=Path("data/media_cache"))
    i18n_config_dir: Path = Field(default=Path("data/i18n"))
    i18n_locales_dir: Path = Field(default=Path("data/i18n/locales"))

    # Local OAuth Server
    oauth_host: str = Field(default="127.0.0.1")
    oauth_port: int = Field(default=8080)
    public_base_url: str = Field(default="http://127.0.0.1:8080")

    # Scheduling
    weekly_summary_day_of_week: int = Field(default=6, ge=0, le=6)
    weekly_summary_hour: int = Field(default=20, ge=0, le=23)
    weekly_summary_minute: int = Field(default=0, ge=0, le=59)

    draft_ttl_minutes: int = Field(default=30, ge=5, le=180)
    coach_history_limit: int = Field(default=14, ge=2, le=40)

    # Barcode & Open Food Facts
    openfoodfacts_user_agent: str = Field(
        default="MiniHealthCoach/0.1 (https://github.com/frbelotto/health-coach-bot)",
        description="User-Agent header sent to Open Food Facts API v2",
    )

    @model_validator(mode="before")
    @classmethod
    def _capture_provider_env(cls, data: Any) -> Any:
        """Capture extra provider environment variables into SecretStr map."""
        if not isinstance(data, dict):
            return data

        known_lower: set[str] = set()
        for field_name, field_info in cls.model_fields.items():
            known_lower.add(field_name.lower())
            if isinstance(field_info.alias, str):
                known_lower.add(field_info.alias.lower())
            if isinstance(field_info.validation_alias, str):
                known_lower.add(field_info.validation_alias.lower())

        cleaned = dict(data)
        captured: dict[str, SecretStr] = {}

        for raw_key, raw_val in list(cleaned.items()):
            if not isinstance(raw_key, str) or raw_key.strip().lower() in known_lower:
                continue
            cleaned.pop(raw_key, None)
            if raw_val is None:
                continue
            val_str = raw_val.get_secret_value() if isinstance(raw_val, SecretStr) else str(raw_val)
            if not val_str.strip():
                continue
            env_key = raw_key.strip().upper()
            if not env_key:
                continue
            captured[env_key] = (
                raw_val if isinstance(raw_val, SecretStr) else SecretStr(val_str.strip())
            )

        explicit_key = next(
            (k for k in cleaned if isinstance(k, str) and k.strip().lower() == "provider_env"),
            None,
        )
        if explicit_key is not None:
            explicit_raw = cleaned.pop(explicit_key)
            if isinstance(explicit_raw, dict):
                for p_key, p_val in explicit_raw.items():
                    if not isinstance(p_key, str) or p_val is None:
                        continue
                    val_str = p_val.get_secret_value() if isinstance(p_val, SecretStr) else str(p_val)
                    if not val_str.strip():
                        continue
                    env_key = p_key.strip().upper()
                    if not env_key:
                        continue
                    captured[env_key] = (
                        p_val if isinstance(p_val, SecretStr) else SecretStr(val_str.strip())
                    )

        if captured or explicit_key is not None:
            cleaned["provider_env"] = captured

        return cleaned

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


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
