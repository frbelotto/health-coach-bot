import contextlib
import html
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import httpx2
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse

from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.google_health.oauth import (
    GOOGLE_HEALTH_SCOPES,
    GOOGLE_TOKEN_URL,
    extract_oauth_error_code,
    revoke_google_token,
)
from app.google_health.scoped import (
    GoogleHealthAccountNotLinkedError,
    GoogleHealthAPIError,
    GoogleHealthAuthError,
)
from app.i18n.service import I18nService, i18n_for_user
from app.observability import suppress_diagnostics

logger = logging.getLogger(__name__)

OAUTH_SECURITY_HEADERS: frozendict[str, str] = frozendict(
    {
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    }
)
_SAFE_OAUTH_ERROR_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_CODE_TAG_RE = re.compile(r"&lt;(/?)code&gt;")

type OAuthCompleteCallback = Callable[[int, str, str | None, list[str] | None], Awaitable[None]]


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


def _render_oauth_page(
    title: str,
    heading: str,
    paragraphs: tuple[tuple[str, bool], ...],
    *,
    extra_html: str = "",
    status_code: int = 400,
) -> HTMLResponse:
    """Render a heading plus escaped paragraphs for an OAuth callback status page."""
    parts = [f"<h2>{_escape_oauth_text(heading)}</h2>"]
    parts.extend(
        f"<p>{_escape_oauth_text(text, allow_code=allow_code)}</p>"
        for text, allow_code in paragraphs
    )
    if extra_html:
        parts.append(extra_html)
    return _render_oauth_html(title, "".join(parts), status_code=status_code)


def _render_not_linked_page(title: str, user_i18n: Any, redirect_uri: str | None) -> HTMLResponse:
    """Render the ACCOUNT_NOT_LINKED error page with a safe HTTPS onboarding link when present."""
    safe_uri = (
        redirect_uri
        if isinstance(redirect_uri, str) and redirect_uri.startswith("https://")
        else None
    )
    link_html = (
        f'<p><a href="{html.escape(safe_uri, quote=True)}" rel="noopener noreferrer">'
        f"{html.escape(safe_uri)}</a></p>"
        if safe_uri
        else ""
    )
    return _render_oauth_page(
        title,
        user_i18n.msg("oauth_page.error_not_linked_heading"),
        ((user_i18n.msg("oauth_page.error_not_linked_body"), True),),
        extra_html=link_html,
        status_code=400,
    )


async def _notify_oauth_complete(
    callback: OAuthCompleteCallback | None,
    telegram_user_id: int,
    status: str,
    redirect_uri: str | None,
    missing_scopes: list[str] | None,
) -> None:
    """Invoke the optional OAuth completion callback without failing the HTTP response."""
    if callback is None:
        return
    try:
        await callback(telegram_user_id, status, redirect_uri, missing_scopes)
    except Exception as notify_exc:
        logger.warning(
            "Failed to notify user %s of OAuth %s: %s",
            telegram_user_id,
            status,
            notify_exc,
        )


async def _post_token_exchange(
    client: httpx2.AsyncClient, payload: dict[str, str]
) -> dict[str, Any]:
    """POST the authorization_code exchange payload and validate a JSON object response."""
    resp = await client.post(GOOGLE_TOKEN_URL, data=payload)
    if resp.status_code >= 400:
        error_code = extract_oauth_error_code(resp)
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
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=400,
            detail="Failed to exchange authorization code with Google OAuth.",
        )
    return data


async def _verify_and_persist_tokens(
    *,
    client: httpx2.AsyncClient,
    settings: Settings,
    db: Database,
    gh_client: GoogleHealthClient | None,
    telegram_user_id: int,
    access_token: str,
    refresh_token: str,
    new_refresh_token: str | None,
    expires_in: int,
    scope: str,
) -> None:
    """Verify Google Health linkage and persist tokens, revoking newly minted tokens on failure."""
    verifier = gh_client or GoogleHealthClient(settings, db, http_client=client)
    try:
        await verifier.verify_account_linked(access_token)
    except GoogleHealthAccountNotLinkedError:
        await revoke_google_token(str(new_refresh_token or access_token), http_client=client)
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
                access_token=access_token,
                refresh_token=refresh_token,
                expires_in_seconds=expires_in,
                scope=scope,
                reset_refresh_issued_at=bool(new_refresh_token),
            )
    except Exception:
        await revoke_google_token(str(new_refresh_token or access_token), http_client=client)
        raise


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
        gh_client.http_client if gh_client is not None else httpx2.AsyncClient(timeout=20.0)
    )
    try:
        data = await _post_token_exchange(client, payload)
        access_token = data.get("access_token")
        new_refresh_token = data.get("refresh_token")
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

        await _verify_and_persist_tokens(
            client=client,
            settings=settings,
            db=db,
            gh_client=gh_client,
            telegram_user_id=telegram_user_id,
            access_token=str(access_token),
            refresh_token=str(refresh_token),
            new_refresh_token=str(new_refresh_token) if new_refresh_token else None,
            expires_in=expires_in,
            scope=scope,
        )
        return missing_scopes
    finally:
        if owns_client:
            await client.aclose()


def create_oauth_app(
    settings: Settings,
    db: Database,
    i18n: I18nService | None = None,
    gh_client: GoogleHealthClient | None = None,
    on_oauth_complete: OAuthCompleteCallback | None = None,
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
        code: Annotated[str | None, Query()] = None,
        state: Annotated[str | None, Query()] = None,
        error: Annotated[str | None, Query()] = None,
    ) -> HTMLResponse:
        with suppress_diagnostics():
            return await _handle_oauth_callback(code=code, state=state, error=error)

    async def _handle_oauth_callback(
        *,
        code: str | None,
        state: str | None,
        error: str | None,
    ) -> HTMLResponse:
        page_title = active_i18n.msg("oauth_page.title")

        if error:
            if state:
                await db.consume_oauth_state(state)
            safe_error = _sanitize_oauth_error_code(error)
            return _render_oauth_page(
                page_title,
                active_i18n.msg("oauth_page.error_denied_heading"),
                (
                    (active_i18n.msg("oauth_page.error_denied_detail", error=safe_error), True),
                    (active_i18n.msg("oauth_page.error_denied_hint"), True),
                ),
            )

        if not code or not state:
            return _render_oauth_page(
                page_title,
                active_i18n.msg("oauth_page.error_missing_params_heading"),
                ((active_i18n.msg("oauth_page.error_missing_params_body"), True),),
            )

        telegram_user_id = await db.consume_oauth_state(state)
        user = await db.get_user(telegram_user_id) if telegram_user_id is not None else None
        if telegram_user_id is None or user is None:
            return _render_oauth_page(
                page_title,
                active_i18n.msg("oauth_page.error_invalid_state_heading"),
                ((active_i18n.msg("oauth_page.error_invalid_state_body"), True),),
            )

        user_i18n = i18n_for_user(active_i18n, user)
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
            await _notify_oauth_complete(
                on_oauth_complete, telegram_user_id, "account_not_linked", exc.redirect_uri, None
            )
            return _render_not_linked_page(user_title, user_i18n, exc.redirect_uri)
        except (
            HTTPException,
            GoogleHealthAuthError,
            GoogleHealthAPIError,
            httpx2.HTTPError,
            ValueError,
            KeyError,
            RuntimeError,
        ) as exc:
            logger.warning(
                "OAuth callback token exchange failed for user=%s: %s",
                telegram_user_id,
                exc.__class__.__name__,
            )
            return _render_oauth_page(
                user_title,
                user_i18n.msg("oauth_page.error_exchange_failed_heading"),
                ((user_i18n.msg("oauth_page.error_exchange_failed_body"), True),),
            )

        await _notify_oauth_complete(
            on_oauth_complete, telegram_user_id, "connected", None, missing_scopes
        )
        paragraphs: list[tuple[str, bool]] = [
            (user_i18n.msg("oauth_page.success_body_stored"), False),
        ]
        if missing_scopes:
            paragraphs.append((user_i18n.msg("oauth_page.partial_scopes_note"), True))
        paragraphs.append((user_i18n.msg("oauth_page.success_body_close"), False))
        return _render_oauth_page(
            user_title,
            user_i18n.msg("oauth_page.success_heading"),
            tuple(paragraphs),
            status_code=200,
        )

    return app
