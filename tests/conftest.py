import os

os.environ.setdefault("PTB_TIMEDELTA", "1")

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from cryptography.fernet import Fernet
from PIL import Image

from app.ai.models import HydrationItem, MealAnalysisResult, MealItem, MealType
from app.ai.providers import AllowedProvider, UserLLMConfig
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthClient

TEST_FERNET_KEY: str = Fernet.generate_key().decode("utf-8")
TEST_LLM_CONFIG: UserLLMConfig = UserLLMConfig.from_preset(
    AllowedProvider.GOOGLE,
    "AIzaTestFakeKey1234567890",
)

_SETTINGS_ENV_NAMES: frozenset[str] = frozenset(name.lower() for name in Settings.model_fields)


@pytest.fixture(autouse=True)
def _isolate_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip Settings-matching environment variables before each test.

    Constraints:
        - Matches keys case-insensitively to align with `pydantic-settings`.
        - Runs before test execution so explicit `monkeypatch.setenv(...)` calls
          inside a test body still take effect when calling `Settings()` directly.
    """
    for key in list(os.environ):
        if key.lower() in _SETTINGS_ENV_NAMES:
            monkeypatch.delenv(key, raising=False)


def make_test_settings(tmp_path: Path | None = None, **overrides: object) -> Settings:
    """Create isolated test Settings without reading `.env` or `os.environ`."""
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


class RecordingBot:
    """Reusable async Telegram Bot stub recording sent, edited, and deleted messages."""

    def __init__(self, *, username: str = "health_coach_test_bot") -> None:
        self.username = username
        self.sent_messages: list[dict[str, object]] = []
        self.edited_messages: list[dict[str, object]] = []
        self.deleted_messages: list[dict[str, object]] = []
        self.chat_actions: list[dict[str, object]] = []
        self._next_id = 500
        self.set_my_commands = AsyncMock()
        self.delete_my_commands = AsyncMock()
        self.get_me = AsyncMock(return_value=SimpleNamespace(username=username))

    async def send_message(self, **kwargs: object) -> SimpleNamespace:
        self._next_id += 1
        record = dict(kwargs)
        record["message_id"] = self._next_id
        self.sent_messages.append(record)
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, **kwargs: object) -> bool:
        self.edited_messages.append(dict(kwargs))
        return True

    async def delete_message(self, **kwargs: object) -> bool:
        self.deleted_messages.append(dict(kwargs))
        return True

    async def send_chat_action(self, **kwargs: object) -> bool:
        self.chat_actions.append(dict(kwargs))
        return True


def make_test_jpeg_bytes(
    size: tuple[int, int] = (64, 64),
    color: tuple[int, int, int] = (180, 110, 80),
) -> bytes:
    """Generate minimal in-memory JPEG bytes for meal photo tests."""
    img = Image.new("RGB", size, color=color)
    buf = BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def make_sample_meal(
    title: str = "Grilled Chicken",
    *,
    with_hydration: bool = False,
) -> MealAnalysisResult:
    """Build a deterministic MealAnalysisResult for draft/retry/cleanup tests."""
    return MealAnalysisResult(
        summary_title=title,
        meal_type=MealType.LUNCH,
        consumed_at_iso="2026-12-07T12:30:00Z",
        recommended_granularity="grouped",
        items=[
            MealItem(
                name=title,
                portion_description="180g",
                calories_kcal=420.0,
                carbs_grams=10.0,
                fat_grams=22.0,
                protein_grams=44.0,
            )
        ],
        hydration=[HydrationItem(beverage_name="Water", milliliters=350.0)]
        if with_hydration
        else [],
    )


async def make_connected_gh_db(
    tmp_path: Path,
    *,
    user_id: int = 777,
    http_client: httpx2.AsyncClient | None = None,
    access_token: str = "acc-token",
    refresh_token: str = "ref-token",
    expires_in_seconds: int = 3600,
    scope: str = "s",
) -> tuple[Settings, Database, GoogleHealthClient]:
    """Create an initialized DB with an admin user and saved OAuth tokens plus GoogleHealthClient."""
    settings = make_test_settings(tmp_path, admin_telegram_user_id=user_id)
    db = Database(settings.database_path, encryption_key=TEST_FERNET_KEY)
    await db.init()
    await db.ensure_admin_user(user_id)
    await db.save_oauth_tokens(
        user_id,
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in_seconds=expires_in_seconds,
        scope=scope,
    )
    gh_client = GoogleHealthClient(settings, db, http_client=http_client)
    return settings, db, gh_client
