import os

os.environ.setdefault("PTB_TIMEDELTA", "1")

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from cryptography.fernet import Fernet
from PIL import Image
from telegram.constants import ChatType

from app.ai.models import HydrationItem, MealAnalysisResult, MealItem, MealType
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.i18n.service import I18nService
from app.llm_types import AllowedProvider, UserLLMConfig

_UNSET: Any = object()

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
        self.sent_documents: list[dict[str, object]] = []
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

    async def send_document(self, **kwargs: object) -> SimpleNamespace:
        self._next_id += 1
        record = dict(kwargs)
        record["message_id"] = self._next_id
        self.sent_documents.append(record)
        return SimpleNamespace(message_id=self._next_id)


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


async def make_db(
    tmp_path: Path,
    *,
    admin_id: int | None = 100,
    with_oauth: bool = False,
    with_llm: bool = False,
    db_path: Path | None = None,
    encryption_key: str = TEST_FERNET_KEY,
) -> Database:
    """Create an initialized encrypted test DB with optional admin, OAuth tokens, and LLM config."""
    resolved_path = db_path if db_path is not None else tmp_path / "health_coach.db"
    database = Database(resolved_path, encryption_key=encryption_key)
    await database.init()
    if admin_id is not None:
        await database.ensure_admin_user(admin_id)
        if with_oauth:
            await database.save_oauth_tokens(
                admin_id,
                access_token="acc-token",
                refresh_token="ref-token",
                expires_in_seconds=3600,
                scope="s",
            )
        if with_llm:
            await database.save_user_llm_config(admin_id, TEST_LLM_CONFIG)
    elif with_oauth or with_llm:
        raise ValueError("admin_id is required when with_oauth=True or with_llm=True")
    return database


def make_i18n(tmp_path: Path) -> I18nService:
    """Create an I18nService backed by an isolated locales directory under tmp_path."""
    return I18nService(tmp_path / "locales")


def make_update(
    text: str | None = None,
    *,
    user_id: int = 100,
    chat_id: int | None = None,
    chat_type: str | None = ChatType.PRIVATE,
    message_id: int = 10,
    username: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    caption: str | None = None,
    photo: list[Any] | None = None,
    document: Any = None,
    reply_to_message: Any = None,
    reply_text: AsyncMock | None = None,
    reply_html: AsyncMock | None = None,
    delete: AsyncMock | None = None,
    send_action: AsyncMock | None = None,
    effective_user: Any = _UNSET,
    effective_chat: Any = _UNSET,
    message: Any = _UNSET,
) -> SimpleNamespace:
    """Build a minimal Telegram message Update stub using SimpleNamespace and AsyncMock."""
    resolved_chat_id = user_id if chat_id is None else chat_id
    user_ns = (
        SimpleNamespace(id=user_id, username=username, first_name=first_name, last_name=last_name)
        if effective_user is _UNSET
        else effective_user
    )
    chat_ns = SimpleNamespace(
        id=resolved_chat_id,
        type=chat_type,
        send_action=send_action if send_action is not None else AsyncMock(),
    )
    eff_chat = chat_ns if effective_chat is _UNSET else effective_chat
    msg_ns = (
        SimpleNamespace(
            text=text,
            message_id=message_id,
            caption=caption,
            photo=photo,
            document=document,
            reply_to_message=reply_to_message,
            chat=chat_ns,
            reply_text=reply_text if reply_text is not None else AsyncMock(),
            reply_html=reply_html if reply_html is not None else AsyncMock(),
            delete=delete if delete is not None else AsyncMock(),
        )
        if message is _UNSET
        else message
    )
    return SimpleNamespace(
        effective_user=user_ns,
        effective_chat=eff_chat,
        message=msg_ns,
        callback_query=None,
    )


def make_callback_update(
    data: str,
    *,
    user_id: int = 100,
    chat_id: int | None = None,
    chat_type: str | None = ChatType.PRIVATE,
    message_id: int = 20,
    username: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
    answer: AsyncMock | None = None,
    edit_message_text: AsyncMock | None = None,
    edit_message_reply_markup: AsyncMock | None = None,
    delete_message: AsyncMock | None = None,
    reply_text: AsyncMock | None = None,
    reply_html: AsyncMock | None = None,
    send_action: AsyncMock | None = None,
    effective_user: Any = _UNSET,
    effective_chat: Any = _UNSET,
    query_message: Any = _UNSET,
) -> SimpleNamespace:
    """Build a minimal Telegram callback_query Update stub."""
    resolved_chat_id = user_id if chat_id is None else chat_id
    user_ns = (
        SimpleNamespace(id=user_id, username=username, first_name=first_name, last_name=last_name)
        if effective_user is _UNSET
        else effective_user
    )
    chat_ns = SimpleNamespace(
        id=resolved_chat_id,
        type=chat_type,
        send_action=send_action if send_action is not None else AsyncMock(),
    )
    eff_chat = chat_ns if effective_chat is _UNSET else effective_chat
    q_msg = (
        SimpleNamespace(
            message_id=message_id,
            chat=chat_ns,
            reply_text=reply_text if reply_text is not None else AsyncMock(),
            reply_html=reply_html if reply_html is not None else AsyncMock(),
            delete=AsyncMock(),
        )
        if query_message is _UNSET
        else query_message
    )
    query = SimpleNamespace(
        data=data,
        from_user=user_ns,
        answer=answer if answer is not None else AsyncMock(),
        edit_message_text=edit_message_text if edit_message_text is not None else AsyncMock(),
        edit_message_reply_markup=(
            edit_message_reply_markup if edit_message_reply_markup is not None else AsyncMock()
        ),
        delete_message=delete_message if delete_message is not None else AsyncMock(),
        message=q_msg,
    )
    return SimpleNamespace(
        effective_user=user_ns,
        effective_chat=eff_chat,
        message=None,
        callback_query=query,
    )


def make_context(
    *,
    bot: Any = _UNSET,
    settings: Settings | None = None,
    db: Database | None = None,
    i18n: I18nService | None = None,
    gh_client: Any = _UNSET,
    retry_queue: Any = _UNSET,
    job_queue: Any = None,
    args: list[str] | None = None,
    bot_data: dict[str, Any] | None = None,
    **extra_bot_data: Any,
) -> SimpleNamespace:
    """Build a minimal Telegram callback/handler context stub sharing bot_data when provided."""
    data: dict[str, Any] = bot_data if bot_data is not None else {}
    if settings is not None:
        data["settings"] = settings
    if db is not None:
        data["db"] = db
    if i18n is not None:
        data["i18n"] = i18n
    if gh_client is not _UNSET:
        data["gh_client"] = gh_client
    if retry_queue is not _UNSET:
        data["retry_queue"] = retry_queue
    data.update(extra_bot_data)
    return SimpleNamespace(
        bot=RecordingBot() if bot is _UNSET else bot,
        job_queue=job_queue,
        args=[] if args is None else list(args),
        bot_data=data,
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
    db = await make_db(tmp_path, admin_id=user_id, db_path=settings.database_path)
    await db.save_oauth_tokens(
        user_id,
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in_seconds=expires_in_seconds,
        scope=scope,
    )
    gh_client = GoogleHealthClient(settings, db, http_client=http_client)
    return settings, db, gh_client


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Return isolated test Settings rooted at tmp_path."""
    return make_test_settings(tmp_path)


@pytest.fixture
async def db(tmp_path: Path) -> Database:
    """Return an initialized encrypted test Database with default admin user 100."""
    return await make_db(tmp_path)


@pytest.fixture
def i18n(tmp_path: Path) -> I18nService:
    """Return an I18nService backed by tmp_path/locales."""
    return make_i18n(tmp_path)


@pytest.fixture
def bot() -> RecordingBot:
    """Return a fresh RecordingBot stub."""
    return RecordingBot()
