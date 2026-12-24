from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet

from app.ai.providers import AllowedProvider, UserLLMConfig
from app.config import Settings

TEST_FERNET_KEY: str = Fernet.generate_key().decode("utf-8")
TEST_LLM_CONFIG: UserLLMConfig = UserLLMConfig.from_preset(
    AllowedProvider.GOOGLE,
    "AIzaTestFakeKey1234567890",
)

_SETTINGS_ENV_NAMES: frozenset[str] = frozenset(name.lower() for name in Settings.model_fields)


@pytest.fixture(autouse=True)
def _isolate_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip Settings-matching environment variables before each test.

    Intent:
        Prevent host or IDE-injected `.env` values (for example from VS Code's
        `python.envFile`) from leaking into tests via `os.environ`.

    Constraints:
        - Matches keys case-insensitively to align with `pydantic-settings`.
        - Runs before test execution so explicit `monkeypatch.setenv(...)` calls
          inside a test body still take effect when calling `Settings()` directly.
    """
    for key in list(os.environ):
        if key.lower() in _SETTINGS_ENV_NAMES:
            monkeypatch.delenv(key, raising=False)


def make_test_settings(tmp_path: Path | None = None, **overrides: object) -> Settings:
    """Create isolated test Settings without reading `.env` or `os.environ`.

    Intent:
        Provide deterministic Settings instances for tests so optional fields
        always keep their declared defaults unless explicitly overridden.

    Constraints:
        - Must ignore both `.env` (`_env_file=None`) and any `Settings`-matching
          keys present in `os.environ` at call time.
    """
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
    clean_env = {k: v for k, v in os.environ.items() if k.lower() not in _SETTINGS_ENV_NAMES}
    with patch.dict(os.environ, clean_env, clear=True):
        return Settings(**defaults)  # type: ignore[arg-type]
