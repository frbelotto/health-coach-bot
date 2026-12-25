from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.google_health.client import GoogleHealthClient
from app.google_health.scoped import GoogleHealthAccountNotLinkedError
from app.i18n.service import I18nService
from app.oauth_server import GOOGLE_HEALTH_SCOPES, create_oauth_app, exchange_code_for_tokens
from app.telegram.callbacks import handle_callback_query
from app.telegram.features.account import cmd_auth, cmd_delete_data, cmd_disconnect
from tests.conftest import (
    RecordingBot,
    make_callback_update,
    make_context,
    make_db,
    make_test_settings,
    make_update,
)


@pytest.mark.asyncio
async def test_per_user_oauth_isolation_and_funnel_callback(
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Verify /oauth/start is removed and /oauth/callback isolates tokens per user."""
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=111,
        google_client_id="client-id",
        google_client_secret="client-secret",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
    )
    db = await make_db(tmp_path, admin_id=None)
    await db.ensure_admin_user(111, username="admin")
    raw_tok, _ = await db.create_invite_token(created_by=111, label="member")
    await db.redeem_invite_token(
        raw_tok, telegram_user_id=222, username="member", display_name="Member"
    )
    await db.save_oauth_state("state-member-222", 222, ttl_minutes=15)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return httpx2.Response(
                200,
                json={
                    "access_token": "acc-222",
                    "refresh_token": "ref-222",
                    "expires_in": 3600,
                    "scope": "scope1",
                },
            )
        if request.url.path == "/v4/users/me/identity":
            assert request.headers["Authorization"] == "Bearer acc-222"
            return httpx2.Response(200, json={"legacyUserId": "fitbit-222"})
        return httpx2.Response(404)

    notifications: list[tuple[int, str, str | None]] = []

    async def on_complete(
        uid: int,
        status: str,
        redirect_uri: str | None,
        missing_scopes: list[str] | None = None,
    ) -> None:
        notifications.append((uid, status, redirect_uri))

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        gh_client = GoogleHealthClient(settings, db, http_client=http_client)
        app = create_oauth_app(
            settings,
            db,
            i18n=i18n,
            gh_client=gh_client,
            on_oauth_complete=on_complete,
        )
        with TestClient(app) as client:
            assert client.get("/oauth/start").status_code == 404
            resp = client.get(
                "/oauth/callback", params={"code": "code-222", "state": "state-member-222"}
            )
            assert resp.status_code == 200
            assert "Google Health connected" in resp.text

    assert await db.get_oauth_tokens(111) is None
    tok222 = await db.get_oauth_tokens(222)
    assert tok222 is not None and tok222.access_token == "acc-222"
    assert notifications == [(222, "connected", None)]


@pytest.mark.asyncio
async def test_users_get_identity_account_not_linked_revokes_and_skips_db(tmp_path: Path) -> None:
    """Verify ACCOUNT_NOT_LINKED revokes OAuth token, stores nothing, and surfaces redirect_uri."""
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=111,
        google_client_id="client-id",
        google_client_secret="client-secret",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
    )
    db = await make_db(tmp_path, admin_id=111)

    revoked_tokens: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return httpx2.Response(
                200,
                json={
                    "access_token": "acc-unlinked",
                    "refresh_token": "ref-unlinked",
                    "expires_in": 3600,
                    "scope": "scope1",
                },
            )
        if request.url.path == "/v4/users/me/identity":
            return httpx2.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "status": "FAILED_PRECONDITION",
                        "details": [
                            {
                                "reason": "ACCOUNT_NOT_LINKED",
                                "metadata": {
                                    "redirect_uri": "https://health.google.com/link?foo=1"
                                },
                            }
                        ],
                    }
                },
            )
        if request.url.path == "/revoke":
            revoked_tokens.append(request.content.decode("utf-8"))
            return httpx2.Response(200)
        return httpx2.Response(404)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        with pytest.raises(GoogleHealthAccountNotLinkedError) as exc_info:
            await exchange_code_for_tokens(
                code="code-1",
                settings=settings,
                db=db,
                telegram_user_id=111,
                http_client=http_client,
            )

    assert exc_info.value.redirect_uri == "https://health.google.com/link?foo=1"
    assert await db.get_oauth_tokens(111) is None
    assert any("ref-unlinked" in item for item in revoked_tokens)


@pytest.mark.asyncio
async def test_privacy_consent_gate_and_disconnect(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Verify /auth requires privacy acceptance first and /disconnect revokes & deletes tokens."""
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=111,
        google_client_id="client-id",
        google_client_secret="client-secret",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
    )
    db = await make_db(tmp_path, admin_id=111)
    await db.update_user_locale(
        111,
        language_code="en-US",
        language_name="English",
        iana_timezone="UTC",
    )
    ctx = make_context(bot=SimpleNamespace(), settings=settings, db=db, i18n=i18n)

    auth_upd = make_update(user_id=111)
    await cmd_auth(auth_upd, ctx)
    assert "Privacy" in auth_upd.message.reply_html.await_args.args[0]
    assert (await db.get_user(111)).privacy_accepted_at is None

    accept_cb = make_callback_update("privacy:accept", user_id=111)
    await handle_callback_query(accept_cb, ctx)
    assert (await db.get_user(111)).privacy_accepted_at is not None
    assert (
        "accounts.google.com/o/oauth2/v2/auth"
        in accept_cb.callback_query.edit_message_text.await_args.kwargs["text"]
    )

    # Connect then /disconnect
    await db.save_oauth_tokens(
        111,
        access_token="acc-111",
        refresh_token="ref-111",
        expires_in_seconds=3600,
        scope="scope1",
    )
    revoke_mock = AsyncMock(return_value=True)
    monkeypatch.setattr("app.telegram.features.account.revoke_google_token", revoke_mock)
    await cmd_disconnect(make_update(user_id=111), ctx)
    revoke_mock.assert_awaited_once_with("ref-111")
    assert await db.get_oauth_tokens(111) is None


@pytest.mark.asyncio
async def test_delete_data_member_vs_admin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    i18n: I18nService,
    bot: RecordingBot,
) -> None:
    """Verify member /delete_data offboards completely while admin /delete_data preserves role."""
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=111,
        google_client_id="client-id",
        google_client_secret="client-secret",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
    )
    db = await make_db(tmp_path, admin_id=111)
    raw_tok, _ = await db.create_invite_token(created_by=111, label="member")
    await db.redeem_invite_token(
        raw_tok, telegram_user_id=222, username="member", display_name="Member"
    )
    for uid in (111, 222):
        await db.save_oauth_tokens(
            uid,
            access_token=f"acc-{uid}",
            refresh_token=f"ref-{uid}",
            expires_in_seconds=3600,
            scope="scope1",
        )

    revoke_mock = AsyncMock(return_value=True)
    monkeypatch.setattr("app.telegram.features.account.revoke_google_token", revoke_mock)
    retry_queue = SimpleNamespace(cancel_all_for_user=lambda uid: 1)
    ctx = make_context(bot=bot, settings=settings, db=db, i18n=i18n, retry_queue=retry_queue)

    # Member confirmation prompt & deletion
    member_upd = make_update(user_id=222)
    await cmd_delete_data(member_upd, ctx)
    assert "need a new invite" in member_upd.message.reply_html.await_args.args[0]

    await handle_callback_query(make_callback_update("deldata:confirm", user_id=222), ctx)
    assert await db.get_user(222) is None
    assert await db.get_oauth_tokens(222) is None
    bot.delete_my_commands.assert_awaited_once()

    # Admin deletion preserves admin row & role
    await handle_callback_query(make_callback_update("deldata:confirm", user_id=111), ctx)
    admin_user = await db.get_user(111)
    assert admin_user is not None and admin_user.role == "admin"
    assert await db.get_oauth_tokens(111) is None


@pytest.mark.asyncio
async def test_oauth_app_security_headers_healthz_error_state_and_xss_escape(
    tmp_path: Path,
    i18n: I18nService,
) -> None:
    """Verify strict security headers, openapi disabled, /healthz 503, error state consumption, and XSS escape."""
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=111,
        google_client_id="client-id",
        google_client_secret="client-secret",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
    )
    db = await make_db(tmp_path, admin_id=111)
    await db.save_oauth_state("state-to-consume-on-error", 111, ttl_minutes=15)

    unhealthy_app = create_oauth_app(
        settings,
        db,
        i18n=i18n,
        healthcheck=AsyncMock(return_value=False),
    )
    with TestClient(unhealthy_app) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/healthz").status_code == 503

        resp = client.get(
            "/oauth/callback",
            params={"error": "<script>alert(1)</script>", "state": "state-to-consume-on-error"},
        )
        assert resp.status_code == 400
        assert "<script>" not in resp.text
        assert "alert(1)" not in resp.text
        assert "<code>authorization_denied</code>" in resp.text
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("referrer-policy") == "no-referrer"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert "frame-ancestors 'none'" in resp.headers.get("content-security-policy", "")

    assert await db.consume_oauth_state("state-to-consume-on-error") is None


@pytest.mark.asyncio
async def test_exchange_code_partial_scopes_and_preserves_refresh_issued_at(
    tmp_path: Path,
) -> None:
    """Partial scopes are accepted with missing_scopes returned; reused refresh keeps refresh_issued_at."""
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=111,
        google_client_id="client-id",
        google_client_secret="client-secret",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
    )
    db = await make_db(tmp_path, admin_id=111)
    await db.save_oauth_tokens(
        111,
        access_token="old-acc",
        refresh_token="existing-ref",
        expires_in_seconds=3600,
        scope=GOOGLE_HEALTH_SCOPES[0],
    )
    original_tokens = await db.get_oauth_tokens(111)
    assert original_tokens is not None
    # Age refresh_issued_at slightly to verify it is NOT reset when Google omits refresh_token.
    await db.mark_oauth_expiry_alert_sent(111)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return httpx2.Response(
                200,
                json={
                    "access_token": "new-acc",
                    "expires_in": 3600,
                    "scope": GOOGLE_HEALTH_SCOPES[0],
                },
            )
        if request.url.path == "/v4/users/me/identity":
            return httpx2.Response(200, json={"legacyUserId": "fitbit-111"})
        return httpx2.Response(404)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        missing = await exchange_code_for_tokens(
            code="code-partial",
            settings=settings,
            db=db,
            telegram_user_id=111,
            http_client=http_client,
        )

    assert len(missing) == len(GOOGLE_HEALTH_SCOPES) - 1
    updated = await db.get_oauth_tokens(111)
    assert updated is not None
    assert updated.refresh_token == "existing-ref"
    assert updated.expiry_alert_sent is True
    assert abs((updated.refresh_issued_at - original_tokens.refresh_issued_at).total_seconds()) < 1
    assert datetime.now(UTC) - updated.refresh_issued_at < timedelta(minutes=1)


@pytest.mark.asyncio
async def test_exchange_code_does_not_revoke_existing_refresh_token_on_unlinked_error(
    tmp_path: Path,
) -> None:
    """When Google omits refresh_token and account is unlinked, revoke only the new access_token."""
    settings = make_test_settings(
        tmp_path,
        admin_telegram_user_id=111,
        google_client_id="client-id",
        google_client_secret="client-secret",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
    )
    db = await make_db(tmp_path, admin_id=111)
    await db.save_oauth_tokens(
        111,
        access_token="old-acc",
        refresh_token="existing-ref-do-not-revoke",
        expires_in_seconds=3600,
        scope="scope1",
    )

    revoked_bodies: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/token":
            return httpx2.Response(
                200,
                json={"access_token": "brand-new-unlinked-acc", "expires_in": 3600},
            )
        if request.url.path == "/v4/users/me/identity":
            return httpx2.Response(
                400,
                json={"error": {"details": [{"reason": "ACCOUNT_NOT_LINKED"}]}},
            )
        if request.url.path == "/revoke":
            revoked_bodies.append(request.content.decode("utf-8"))
            return httpx2.Response(200)
        return httpx2.Response(404)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        with pytest.raises(GoogleHealthAccountNotLinkedError):
            await exchange_code_for_tokens(
                code="code-unlinked",
                settings=settings,
                db=db,
                telegram_user_id=111,
                http_client=http_client,
            )

    assert len(revoked_bodies) == 1
    assert "brand-new-unlinked-acc" in revoked_bodies[0]
    assert "existing-ref-do-not-revoke" not in revoked_bodies[0]


@pytest.mark.asyncio
async def test_oauth_state_cross_user_hijack_and_revoked_user_rejected(tmp_path: Path) -> None:
    """Verify OAuth state cannot be replayed or completed for a revoked/deleted user."""
    settings = make_test_settings(
        tmp_path,
        google_client_id="cid",
        google_client_secret="csec",
        google_redirect_uri="https://bot.tail.ts.net/oauth/callback",
    )
    db = await make_db(tmp_path, admin_id=100, db_path=settings.database_path)
    raw_tok, _ = await db.create_invite_token(created_by=100, label="member")
    await db.redeem_invite_token(
        raw_tok, telegram_user_id=202, username="member", display_name="Member"
    )
    await db.save_oauth_state("state-202", 202, ttl_minutes=15)

    # Revoke member 202 before callback arrives
    await db.delete_user_completely(202)

    app = create_oauth_app(settings, db, i18n=I18nService(settings.i18n_locales_dir))
    with TestClient(app) as client:
        resp = client.get("/oauth/callback", params={"code": "code-202", "state": "state-202"})
        assert resp.status_code == 400
        # Replay attempt also fails
        replay = client.get("/oauth/callback", params={"code": "code-202", "state": "state-202"})
        assert replay.status_code == 400

    assert await db.get_oauth_tokens(100) is None
    assert await db.get_oauth_tokens(202) is None


@pytest.mark.asyncio
async def test_account_not_linked_unsafe_redirect_uri_xss_blocked(tmp_path: Path) -> None:
    """Verify non-https redirect_uri values from Google error payloads are never rendered as href."""
    settings = make_test_settings(tmp_path)
    db = await make_db(tmp_path, admin_id=None, db_path=settings.database_path)

    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            400,
            json={
                "error": {
                    "code": 400,
                    "details": [
                        {
                            "reason": "ACCOUNT_NOT_LINKED",
                            "metadata": {"redirect_uri": "javascript:alert(1)"},
                        }
                    ],
                }
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http_client:
        gh = GoogleHealthClient(settings, db, http_client=http_client)
        with pytest.raises(GoogleHealthAccountNotLinkedError) as exc_info:
            await gh.verify_account_linked("acc-tok")

    assert exc_info.value.redirect_uri is None
