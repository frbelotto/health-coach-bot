from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

import app.main as main_module
from app.config import Settings, get_settings
from tests.conftest import TEST_FERNET_KEY, make_test_settings

_REQUIRED_ENV_VARS = (
    "TELEGRAM_BOT_TOKEN",
    "ADMIN_TELEGRAM_USER_ID",
    "TOKEN_ENCRYPTION_KEY",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
)


def test_settings_is_frozen_immutable() -> None:
    """Settings singleton must reject attribute mutations at runtime."""
    settings = make_test_settings()
    with pytest.raises(ValidationError):
        settings.oauth_port = 9000  # type: ignore[misc]
    with pytest.raises(ValidationError):
        settings.admin_telegram_user_id = 200  # type: ignore[misc]


def test_settings_requires_five_core_fields_without_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Constructing Settings without required env vars must fail with all 5 missing fields."""
    for var_name in _REQUIRED_ENV_VARS:
        monkeypatch.delenv(var_name, raising=False)

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)  # type: ignore[call-arg]

    missing_fields = {
        err["loc"][0] for err in exc_info.value.errors() if err.get("type") == "missing"
    }
    assert missing_fields == {
        "telegram_bot_token",
        "admin_telegram_user_id",
        "token_encryption_key",
        "google_client_id",
        "google_client_secret",
    }


@pytest.mark.parametrize(
    "field_name",
    [
        "telegram_bot_token",
        "google_client_id",
        "google_client_secret",
        "token_encryption_key",
    ],
)
@pytest.mark.parametrize("bad_value", ["", "   ", "\t\n"])
def test_settings_rejects_empty_or_whitespace_secrets_and_ids(
    field_name: str,
    bad_value: str,
) -> None:
    """Empty or whitespace-only values must fail validation."""
    with pytest.raises(ValidationError):
        make_test_settings(**{field_name: bad_value})


def test_settings_strips_surrounding_whitespace_from_secrets_and_client_id() -> None:
    """Valid secrets and client IDs have surrounding whitespace stripped."""
    settings = make_test_settings(
        telegram_bot_token="  123456:token-abc  ",
        google_client_id="  client-id-123  ",
        google_client_secret="  client-secret-xyz  ",
        token_encryption_key=f"  {TEST_FERNET_KEY}  ",
    )
    assert settings.telegram_bot_token.get_secret_value() == "123456:token-abc"
    assert settings.google_client_id == "client-id-123"
    assert settings.google_client_secret.get_secret_value() == "client-secret-xyz"
    assert settings.token_encryption_key.get_secret_value() == TEST_FERNET_KEY


def test_settings_validates_fernet_key_without_leaking_secret() -> None:
    """Invalid Fernet keys fail fast with a fixed message that never echoes the secret input."""
    secret_marker = "not-a-valid-fernet-key-secret-marker"
    with pytest.raises(ValidationError, match="TOKEN_ENCRYPTION_KEY is invalid") as exc_info:
        make_test_settings(token_encryption_key=secret_marker)

    assert secret_marker not in str(exc_info.value)

    valid = make_test_settings(token_encryption_key=TEST_FERNET_KEY)
    assert valid.token_encryption_key.get_secret_value() == TEST_FERNET_KEY


@pytest.mark.parametrize("bad_admin_id", [0, -1, -999])
def test_admin_telegram_user_id_must_be_positive(bad_admin_id: int) -> None:
    """Zero and negative admin IDs are rejected at Settings construction."""
    with pytest.raises(ValidationError):
        make_test_settings(admin_telegram_user_id=bad_admin_id)


@pytest.mark.parametrize("good_admin_id", [1, 123456789])
def test_admin_telegram_user_id_accepts_positive_ids(good_admin_id: int) -> None:
    """Positive admin IDs are accepted."""
    assert make_test_settings(admin_telegram_user_id=good_admin_id).admin_telegram_user_id == (
        good_admin_id
    )


def test_oauth_port_bounds() -> None:
    """oauth_port defaults to 8080 and enforces valid TCP port bounds 1..65535."""
    assert make_test_settings().oauth_port == 8080
    assert make_test_settings(oauth_port=1).oauth_port == 1
    assert make_test_settings(oauth_port=65535).oauth_port == 65535

    for bad_port in (0, -1, 65536):
        with pytest.raises(ValidationError):
            make_test_settings(oauth_port=bad_port)


def test_google_redirect_uri_default_preserved_as_str() -> None:
    """google_redirect_uri keeps its local default and exact str runtime type."""
    settings = make_test_settings()
    assert settings.google_redirect_uri == "http://127.0.0.1:8080/oauth/callback"
    assert type(settings.google_redirect_uri) is str


def test_make_test_settings_ignores_process_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """make_test_settings preserves defaults even when Settings env vars exist in os.environ."""
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "https://leaked.example/oauth/callback")
    monkeypatch.setenv("OAUTH_PORT", "9999")
    monkeypatch.setenv("MAX_USERS", "5")

    settings = make_test_settings()
    assert settings.google_redirect_uri == "http://127.0.0.1:8080/oauth/callback"
    assert settings.oauth_port == 8080
    assert settings.max_users == 100


@pytest.mark.asyncio
async def test_get_settings_cache_and_main_run_fail_fast(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """get_settings() caches the Settings singleton and main.run() fails fast on missing config."""
    monkeypatch.chdir(tmp_path)
    for var_name in _REQUIRED_ENV_VARS:
        monkeypatch.delenv(var_name, raising=False)

    get_settings.cache_clear()
    try:
        with pytest.raises(ValidationError):
            await main_module.run()

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:env-token")
        monkeypatch.setenv("ADMIN_TELEGRAM_USER_ID", "42")
        monkeypatch.setenv("TOKEN_ENCRYPTION_KEY", TEST_FERNET_KEY)
        monkeypatch.setenv("GOOGLE_CLIENT_ID", "env-client-id")
        monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "env-client-secret")

        get_settings.cache_clear()
        first = get_settings()
        second = get_settings()
        assert first is second
        assert first.admin_telegram_user_id == 42
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("bad_host", ["", "   ", "\t"])
def test_settings_rejects_empty_oauth_host(bad_host: str) -> None:
    """Empty OAUTH_HOST must be rejected so Uvicorn cannot bind all interfaces unintentionally."""
    with pytest.raises(ValidationError):
        make_test_settings(oauth_host=bad_host)


@pytest.mark.parametrize(
    "bad_uri",
    [
        "",
        "   ",
        "not-a-url",
        "ftp://example.com/oauth/callback",
        "http://public.example.com/oauth/callback",
        "https://example.com/oauth callback",
    ],
)
def test_settings_rejects_invalid_google_redirect_uri(bad_uri: str) -> None:
    """Malformed, non-HTTPS non-loopback, or whitespace-containing redirect URIs fail fast."""
    with pytest.raises(ValidationError):
        make_test_settings(google_redirect_uri=bad_uri)


def test_settings_accepts_https_and_loopback_http_redirect_uris() -> None:
    """HTTPS URLs and loopback HTTP URLs are accepted for GOOGLE_REDIRECT_URI."""
    s1 = make_test_settings(google_redirect_uri=" https://node.ts.net/oauth/callback ")
    assert s1.google_redirect_uri == "https://node.ts.net/oauth/callback"
    s2 = make_test_settings(google_redirect_uri="http://localhost:8081/oauth/callback")
    assert s2.google_redirect_uri == "http://localhost:8081/oauth/callback"


@pytest.mark.parametrize("bad_ua", ["", "   ", "Bot/1.0\r\nX-Injected: 1", "Bot/1.0\nEvil"])
def test_settings_rejects_invalid_openfoodfacts_user_agent(bad_ua: str) -> None:
    """Empty or multi-line User-Agent values fail fast at Settings construction."""
    with pytest.raises(ValidationError):
        make_test_settings(openfoodfacts_user_agent=bad_ua)


def test_no_signal_uvicorn_server_does_not_re_raise_signals() -> None:
    """_NoSignalUvicornServer.capture_signals() yields cleanly without hooking OS signals."""
    import uvicorn

    cfg = uvicorn.Config(app=lambda scope, receive, send: None, host="127.0.0.1", port=0)
    server = main_module._NoSignalUvicornServer(cfg)
    with server.capture_signals():
        assert server.should_exit is False


def test_draft_ttl_and_auto_refine_bounds() -> None:
    """Validate Settings.draft_ttl_minutes and draft_auto_refine_minutes defaults and bounds."""
    defaults = make_test_settings()
    assert defaults.draft_ttl_minutes == 1440
    assert defaults.draft_auto_refine_minutes == 30

    for valid_ttl in (5, 10080):
        assert make_test_settings(draft_ttl_minutes=valid_ttl).draft_ttl_minutes == valid_ttl
    for bad_ttl in (4, 0, -1, 10081):
        with pytest.raises(ValidationError):
            make_test_settings(draft_ttl_minutes=bad_ttl)

    for valid_auto in (1, 180):
        assert (
            make_test_settings(draft_auto_refine_minutes=valid_auto).draft_auto_refine_minutes
            == valid_auto
        )
    for bad_auto in (0, -1, 181):
        with pytest.raises(ValidationError):
            make_test_settings(draft_auto_refine_minutes=bad_auto)
