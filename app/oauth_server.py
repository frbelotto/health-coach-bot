from __future__ import annotations

import html
import logging
import secrets
from urllib.parse import urlencode

import httpx2
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import Settings
from app.db import Database
from app.i18n.service import I18nService

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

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
}


def _extract_oauth_error_code(resp: httpx2.Response) -> str:
    """Extract only the safe OAuth error code from a token endpoint error response."""
    try:
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("error"):
            return str(payload["error"])
    except Exception:
        pass
    return "unknown_error"


async def build_authorization_url(settings: Settings, db: Database) -> str:
    """Build OAuth 2.0 authorization URL with anti-CSRF state persisted in SQLite."""
    state = secrets.token_urlsafe(24)
    await db.save_oauth_state(state, ttl_minutes=15)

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
    http_client: httpx2.AsyncClient | None = None,
) -> None:
    """Exchange authorization_code for access_token + refresh_token and persist in SQLite."""
    payload = {
        "code": code.strip(),
        "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret.get_secret_value(),
        "redirect_uri": settings.google_redirect_uri,
        "grant_type": "authorization_code",
    }

    owns_client = http_client is None
    client = http_client or httpx2.AsyncClient(timeout=20.0)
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
    finally:
        if owns_client:
            await client.aclose()

    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    expires_in = int(data.get("expires_in", 3600))
    scope = str(data.get("scope", " ".join(GOOGLE_HEALTH_SCOPES)))

    if not access_token:
        raise HTTPException(status_code=400, detail="OAuth response did not include access_token.")

    if not refresh_token:
        existing = await db.get_oauth_tokens()
        if existing and existing.refresh_token:
            refresh_token = existing.refresh_token
        else:
            raise HTTPException(
                status_code=400,
                detail="Google did not return a refresh_token. Retry with prompt=consent.",
            )

    await db.save_oauth_tokens(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in_seconds=expires_in,
        scope=scope,
        reset_refresh_issued_at=True,
    )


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
) -> FastAPI:
    """Create local FastAPI OAuth app (exposed only via Tailscale Serve or loopback)."""
    active_i18n = i18n or I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    app = FastAPI(title="Mini Health Coach OAuth", docs_url=None, redoc_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/oauth/start")
    async def oauth_start() -> RedirectResponse:
        if not settings.google_client_id or not settings.google_client_secret.get_secret_value():
            raise HTTPException(
                status_code=500,
                detail="GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET are not configured.",
            )
        url = await build_authorization_url(settings, db)
        return RedirectResponse(url=url)

    @app.get("/oauth/callback", response_class=HTMLResponse)
    async def oauth_callback(
        code: str | None = Query(default=None),
        state: str | None = Query(default=None),
        error: str | None = Query(default=None),
    ) -> HTMLResponse:
        page_title = active_i18n.msg("oauth_page.title")

        if error:
            escaped_error = html.escape(error)
            return _render_oauth_html(
                page_title,
                (
                    f"<h2>{active_i18n.msg('oauth_page.error_denied_heading')}</h2>"
                    f"<p>{active_i18n.msg('oauth_page.error_denied_detail', error=escaped_error)}</p>"
                    f"<p>{active_i18n.msg('oauth_page.error_denied_hint')}</p>"
                ),
                status_code=400,
            )

        if not code or not state:
            return _render_oauth_html(
                page_title,
                (
                    f"<h2>{active_i18n.msg('oauth_page.error_missing_params_heading')}</h2>"
                    f"<p>{active_i18n.msg('oauth_page.error_missing_params_body')}</p>"
                ),
                status_code=400,
            )

        valid_state = await db.consume_oauth_state(state)
        if not valid_state:
            return _render_oauth_html(
                page_title,
                (
                    f"<h2>{active_i18n.msg('oauth_page.error_invalid_state_heading')}</h2>"
                    f"<p>{active_i18n.msg('oauth_page.error_invalid_state_body')}</p>"
                ),
                status_code=400,
            )

        try:
            await exchange_code_for_tokens(code=code, settings=settings, db=db)
        except Exception as exc:
            logger.warning("OAuth callback token exchange failed: %s", exc)
            return _render_oauth_html(
                page_title,
                (
                    f"<h2>{active_i18n.msg('oauth_page.error_exchange_failed_heading')}</h2>"
                    f"<p>{active_i18n.msg('oauth_page.error_exchange_failed_body')}</p>"
                ),
                status_code=400,
            )

        return _render_oauth_html(
            page_title,
            (
                f"<h2>{active_i18n.msg('oauth_page.success_heading')}</h2>"
                f"<p>{active_i18n.msg('oauth_page.success_body_stored')}</p>"
                f"<p>{active_i18n.msg('oauth_page.success_body_close')}</p>"
            ),
            status_code=200,
        )

    return app
