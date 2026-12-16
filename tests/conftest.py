from __future__ import annotations

from pathlib import Path

from cryptography.fernet import Fernet

from app.ai.providers import AllowedProvider, UserLLMConfig
from app.config import Settings

TEST_FERNET_KEY: str = Fernet.generate_key().decode("utf-8")
TEST_LLM_CONFIG: UserLLMConfig = UserLLMConfig.from_preset(
    AllowedProvider.GOOGLE,
    "AIzaTestFakeKey1234567890",
)


def make_test_settings(tmp_path: Path | None = None, **overrides: object) -> Settings:
    """Create isolated test Settings without reading any local .env file."""
    defaults: dict[str, object] = {
        "_env_file": None,
        "telegram_bot_token": "123456:test-token",
        "admin_telegram_user_id": 100,
        "google_client_id": "test-client-id",
        "google_client_secret": "test-client-secret",
        "token_encryption_key": TEST_FERNET_KEY,
    }
    if tmp_path is not None:
        defaults.update(
            {
                "database_path": tmp_path / "health_coach.db",
                "media_cache_dir": tmp_path / "media_cache",
                "i18n_locales_dir": tmp_path / "locales",
            }
        )
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]
