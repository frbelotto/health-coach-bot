from __future__ import annotations

import contextlib
import html
import inspect
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from urllib.parse import urlencode

import httpx2
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAccountNotLinkedError, GoogleHealthClient
from app.i18n.service import I18nService

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"

GOOGLE_HEALTH_SCOPES = [
    "https://www.googleapis.com/auth/googlehealth.nutrition.writeonly",
    "https://www.googleapis.com/auth/googlehealth.nutrition.readonly",
    "https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly",
    "https://www.googleapis.com/auth/googlehealth.sleep.readonly",
    "https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly",
]

OAUTH_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
}
_SAFE_OAUTH_ERROR_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_CODE_TAG_RE = re.compile(r"&lt;(/?)code&gt;")


def _escape_oauth_text(text: str, *, allow_code: bool = False) -> str:
    """Escape translated text for safe HTML rendering on the OAuth callback page.

    Intent:
        Block stored XSS from untrusted or malformed LLM-translated locale strings
        while preserving balanced ``<code>...</code>`` spans where templates use them.
    """
    escaped = html.escape(text, quote=True)
    if not allow_code:
        return escaped
    open_count = len(re.findall(r"&lt;code&gt;", escaped))
    close_count = len(re.findall(r"&lt;/code&gt;", escaped))
    if open_count != close_count or open_count == 0:
        return escaped
    return _CODE_TAG_RE.sub(lambda m: f"<{m.group(1)}code>", escaped)


def _sanitize_oauth_error_code(raw_error: str) -> str:
    """Validate an OAuth error query parameter against a strict RFC-6749-safe pattern."""
    cleaned = raw_error.strip()
    if _SAFE_OAUTH_ERROR_RE.fullmatch(cleaned):
        return cleaned
    return "authorization_denied"


async def _invoke_oauth_complete(
    callback: Callable[..., Awaitable[None]],
    telegram_user_id: int,
    status: str,
    redirect_uri: str | None,
    missing_scopes: list[str] | None,
) -> None:
    """Invoke ``on_oauth_complete`` passing ``missing_scopes`` when the callback accepts 4 args."""
    sig = inspect.signature(callback)
    params = list(sig.parameters.values())
    accepts_varargs = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)
    if accepts_varargs or len(params) >= 4:
        await callback(telegram_user_id, status, redirect_uri, missing_scopes)
    else:
        await callback(telegram_user_id, status, redirect_uri)


def _extract_oauth_error_code(resp: httpx2.Response) -> str:
    """Extract only the safe OAuth error code from a token endpoint error response."""
    try:
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("error"):
            return str(payload["error"])
    except Exception:
        pass
    return "unknown_error"


async def revoke_google_token(
    token: str,
    *,
    http_client: httpx2.AsyncClient | None = None,
) -> bool:
    """Best-effort Google OAuth token revocation via oauth2.googleapis.com/revoke."""
    cleaned = token.strip()
    if not cleaned:
        return False
    owns_client = http_client is None
    client = http_client or httpx2.AsyncClient(timeout=10.0)
    try:
        resp = await client.post(GOOGLE_REVOKE_URL, data={"token": cleaned})
        if resp.status_code < 400:
            return True
        logger.warning("Google token revocation returned HTTP %s", resp.status_code)
        return False
    except Exception as exc:
        logger.warning("Google token revocation failed: %s", exc)
        return False
    finally:
        if owns_client:
            await client.aclose()


async def build_authorization_url(
    settings: Settings,
    db: Database,
    telegram_user_id: int,
    *,
    ttl_minutes: int = 15,
) -> str:
    """Build OAuth 2.0 authorization URL with per-user anti-CSRF state persisted in SQLite."""
    state = secrets.token_urlsafe(24)
    await db.save_oauth_state(state, telegram_user_id, ttl_minutes=ttl_minutes)

    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": " ".join(GOOGLE_HEALTH_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_code_for_tokens(
    *,
    code: str,
    settings: Settings,
    db: Database,
    telegram_user_id: int,
    http_client: httpx2.AsyncClient | None = None,
    gh_client: GoogleHealthClient | None = None,
) -> list[str]:
    """Exchange authorization_code, verify Google Health linkage, and persist tokens.

    Intent:
        Complete the OAuth 2.0 code exchange while supporting partial-scope grants,
        preserving existing ``refresh_issued_at`` when Google omits a new refresh token,
        and revoking only tokens minted by the current attempt on failure.

    Returns:
        List of requested ``GOOGLE_HEALTH_SCOPES`` that were not granted by the user.
    """
    payload = {
        "code": code.strip(),
        "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret.get_secret_value(),
        "redirect_uri": settings.google_redirect_uri,
        "grant_type": "authorization_code",
    }

    owns_client = http_client is None and gh_client is None
    client = http_client or (
        gh_client._http if gh_client is not None else httpx2.AsyncClient(timeout=20.0)  # noqa: SLF001
    )
    try:
        resp = await client.post(GOOGLE_TOKEN_URL, data=payload)
        if resp.status_code >= 400:
            error_code = _extract_oauth_error_code(resp)
            logger.error(
                "OAuth authorization code exchange failed (status=%s, error=%s)",
                resp.status_code,
                error_code,
            )
            raise HTTPException(
                status_code=400,
                detail="Failed to exchange authorization code with Google OAuth.",
            )
        data = resp.json()

        access_token = data.get("access_token")
        new_refresh_token = data.get("refresh_token")
        received_new_refresh = bool(new_refresh_token)
        refresh_token = new_refresh_token
        expires_in = int(data.get("expires_in", 3600))
        scope = str(data.get("scope", " ".join(GOOGLE_HEALTH_SCOPES)))
        granted_scopes = set(scope.split())
        missing_scopes = [s for s in GOOGLE_HEALTH_SCOPES if s not in granted_scopes]

        if not access_token:
            raise HTTPException(
                status_code=400, detail="OAuth response did not include access_token."
            )

        if not refresh_token:
            existing = await db.get_oauth_tokens(telegram_user_id)
            if existing and existing.refresh_token:
                refresh_token = existing.refresh_token
            else:
                raise HTTPException(
                    status_code=400,
                    detail="Google did not return a refresh_token. Retry with prompt=consent.",
                )

        verifier = gh_client or GoogleHealthClient(settings, db, http_client=client)
        try:
            await verifier.verify_account_linked(str(access_token))
        except GoogleHealthAccountNotLinkedError:
            await revoke_google_token(
                str(new_refresh_token or access_token),
                http_client=client,
            )
            raise

        lock_ctx = (
            gh_client.refresh_lock(telegram_user_id)
            if gh_client is not None
            else contextlib.nullcontext()
        )
        try:
            async with lock_ctx:
                await db.save_oauth_tokens(
                    telegram_user_id,
                    access_token=str(access_token),
                    refresh_token=str(refresh_token),
                    expires_in_seconds=expires_in,
                    scope=scope,
                    reset_refresh_issued_at=received_new_refresh,
                )
        except Exception:
            await revoke_google_token(
                str(new_refresh_token or access_token),
                http_client=client,
            )
            raise

        return missing_scopes
    finally:
        if owns_client:
            await client.aclose()


def _render_oauth_html(title: str, body_html: str, *, status_code: int = 200) -> HTMLResponse:
    """Render a complete HTML response with strict security headers."""
    safe_title = html.escape(title)
    return HTMLResponse(
        content=(
            "<!DOCTYPE html>"
            f"<html><head><meta charset='utf-8'><title>{safe_title}</title></head>"
            "<body style='font-family: -apple-system, sans-serif; padding: 24px;'>"
            f"{body_html}"
            "</body></html>"
        ),
        status_code=status_code,
        headers=OAUTH_SECURITY_HEADERS,
    )


def create_oauth_app(
    settings: Settings,
    db: Database,
    i18n: I18nService | None = None,
    gh_client: GoogleHealthClient | None = None,
    on_oauth_complete: Callable[..., Awaitable[None]] | None = None,
    healthcheck: Callable[[], Awaitable[bool]] | None = None,
) -> FastAPI:
    """Create local FastAPI OAuth app (exposed via Tailscale Funnel on /oauth/callback)."""
    active_i18n = i18n or I18nService(settings.i18n_locales_dir)
    app = FastAPI(
        title="Mini Health Coach OAuth",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        if healthcheck is not None and not await healthcheck():
            return JSONResponse(status_code=503, content={"status": "unhealthy"})
        return JSONResponse(status_code=200, content={"status": "ok"})

    @app.get("/oauth/callback", response_class=HTMLResponse)
    async def oauth_callback(
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> HTMLResponse:
        page_title = active_i18n.msg("oauth_page.title")

        if error:
            if state:
                await db.consume_oauth_state(state)
            safe_error = _sanitize_oauth_error_code(error)
            return _render_oauth_html(
                page_title,
                (
                    f"<h2>{_escape_oauth_text(active_i18n.msg('oauth_page.error_denied_heading'))}</h2>"
                    f"<p>{_escape_oauth_text(active_i18n.msg('oauth_page.error_denied_detail', error=safe_error), allow_code=True)}</p>"
                    f"<p>{_escape_oauth_text(active_i18n.msg('oauth_page.error_denied_hint'), allow_code=True)}</p>"
                ),
                status_code=400,
            )

        if not code or not state:
            return _render_oauth_html(
                page_title,
                (
                    f"<h2>{_escape_oauth_text(active_i18n.msg('oauth_page.error_missing_params_heading'))}</h2>"
                    f"<p>{_escape_oauth_text(active_i18n.msg('oauth_page.error_missing_params_body'), allow_code=True)}</p>"
                ),
                status_code=400,
            )

        telegram_user_id = await db.consume_oauth_state(state)
        if telegram_user_id is None:
            return _render_oauth_html(
                page_title,
                (
                    f"<h2>{_escape_oauth_text(active_i18n.msg('oauth_page.error_invalid_state_heading'))}</h2>"
                    f"<p>{_escape_oauth_text(active_i18n.msg('oauth_page.error_invalid_state_body'), allow_code=True)}</p>"
                ),
                status_code=400,
            )

        user = await db.get_user(telegram_user_id)
        if user is None:
            return _render_oauth_html(
                page_title,
                (
                    f"<h2>{_escape_oauth_text(active_i18n.msg('oauth_page.error_invalid_state_heading'))}</h2>"
                    f"<p>{_escape_oauth_text(active_i18n.msg('oauth_page.error_invalid_state_body'), allow_code=True)}</p>"
                ),
                status_code=400,
            )

        user_i18n = active_i18n.for_user(
            user.language_code or "en",
            iana_timezone=user.iana_timezone or "UTC",
        )
        user_title = user_i18n.msg("oauth_page.title")

        try:
            missing_scopes = await exchange_code_for_tokens(
                code=code,
                settings=settings,
                db=db,
                telegram_user_id=telegram_user_id,
                gh_client=gh_client,
            )
        except GoogleHealthAccountNotLinkedError as exc:
            logger.warning(
                "Google Health account not linked for user=%s during OAuth callback",
                telegram_user_id,
            )
            if on_oauth_complete is not None:
                try:
                    await _invoke_oauth_complete(
                        on_oauth_complete,
                        telegram_user_id,
                        "account_not_linked",
                        exc.redirect_uri,
                        None,
                    )
                except Exception as notify_exc:
                    logger.warning(
                        "Failed to notify user %s of unlinked account: %s",
                        telegram_user_id,
                        notify_exc,
                    )
            safe_uri = (
                exc.redirect_uri
                if isinstance(exc.redirect_uri, str) and exc.redirect_uri.startswith("https://")
                else None
            )
            link_html = (
                f'<p><a href="{html.escape(safe_uri, quote=True)}" rel="noopener noreferrer">'
                f"{html.escape(safe_uri)}</a></p>"
                if safe_uri
                else ""
            )
            return _render_oauth_html(
                user_title,
                (
                    f"<h2>{_escape_oauth_text(user_i18n.msg('oauth_page.error_not_linked_heading'))}</h2>"
                    f"<p>{_escape_oauth_text(user_i18n.msg('oauth_page.error_not_linked_body'), allow_code=True)}</p>"
                    f"{link_html}"
                ),
                status_code=400,
            )
        except Exception as exc:
            logger.warning(
                "OAuth callback token exchange failed for user=%s: %s", telegram_user_id, exc
            )
            return _render_oauth_html(
                user_title,
                (
                    f"<h2>{_escape_oauth_text(user_i18n.msg('oauth_page.error_exchange_failed_heading'))}</h2>"
                    f"<p>{_escape_oauth_text(user_i18n.msg('oauth_page.error_exchange_failed_body'), allow_code=True)}</p>"
                ),
                status_code=400,
            )

        if on_oauth_complete is not None:
            try:
                await _invoke_oauth_complete(
                    on_oauth_complete,
                    telegram_user_id,
                    "connected",
                    None,
                    missing_scopes,
                )
            except Exception as notify_exc:
                logger.warning(
                    "Failed to notify user %s of OAuth success: %s", telegram_user_id, notify_exc
                )

        partial_note_html = (
            f"<p>{_escape_oauth_text(user_i18n.msg('oauth_page.partial_scopes_note'), allow_code=True)}</p>"
            if missing_scopes
            else ""
        )
        return _render_oauth_html(
            user_title,
            (
                f"<h2>{_escape_oauth_text(user_i18n.msg('oauth_page.success_heading'))}</h2>"
                f"<p>{_escape_oauth_text(user_i18n.msg('oauth_page.success_body_stored'))}</p>"
                f"{partial_note_html}"
                f"<p>{_escape_oauth_text(user_i18n.msg('oauth_page.success_body_close'))}</p>"
            ),
            status_code=200,
        )

    return app
