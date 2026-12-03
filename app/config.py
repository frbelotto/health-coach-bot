from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configurações centralizadas da aplicação carregadas via .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Telegram
    telegram_bot_token: str = Field(default="", description="Token do bot gerado no @BotFather")
    allowed_telegram_user_id: int = Field(
        default=0,
        description="ID numérico do único usuário autorizado no Telegram",
    )

    # IA (Pydantic AI)
    gemini_api_key: str = Field(default="", description="Chave da API do Google AI Studio")
    llm_model: str = Field(
        default="google-gla:gemini-4-hydrogen",
        description="Modelo principal no formato <provider>:<model>",
    )
    llm_fallback_models: str = Field(
        default="google-gla:gemini-3.8-flash,google-gla:gemini-3.5-flash-lite",
        description="Lista separada por vírgula de modelos de fallback para erro 429/quota",
    )
    llm_coach_model: str = Field(
        default="",
        description="Modelo opcional específico para o Coach (se vazio, reutiliza llm_model)",
    )

    # Google Cloud OAuth 2.0 (Google Health API v4)
    google_client_id: str = Field(default="")
    google_client_secret: str = Field(default="")
    google_redirect_uri: str = Field(default="http://127.0.0.1:8080/oauth/callback")

    # Segurança & Persistência
    token_encryption_key: str = Field(
        default="",
        description="Chave Fernet opcional para criptografar refresh_token no SQLite",
    )
    database_path: Path = Field(default=Path("data/health_coach.db"))
    media_cache_dir: Path = Field(default=Path("data/media_cache"))

    # Servidor OAuth Local
    oauth_host: str = Field(default="127.0.0.1")
    oauth_port: int = Field(default=8080)
    public_base_url: str = Field(default="http://127.0.0.1:8080")

    # Fuso horário & Agendamentos
    user_timezone: str = Field(default="America/Sao_Paulo")
    weekly_summary_day_of_week: int = Field(default=6, ge=0, le=6)
    weekly_summary_hour: int = Field(default=20, ge=0, le=23)
    weekly_summary_minute: int = Field(default=0, ge=0, le=59)

    draft_ttl_minutes: int = Field(default=30, ge=5, le=180)
    coach_history_limit: int = Field(default=14, ge=2, le=40)

    @field_validator("user_timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.user_timezone)

    @property
    def fallback_model_list(self) -> list[str]:
        return [m.strip() for m in self.llm_fallback_models.split(",") if m.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
