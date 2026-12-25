"""Shared Google OAuth 2.0 endpoints, scopes, auth URL builder, refresh, and revocation."""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import httpx2

from app.google_health.scoped import GoogleHealthAPIError, GoogleHealthAuthError

if TYPE_CHECKING:
    from app.config import Settings
    from app.db import Database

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


def extract_oauth_error_code(resp: httpx2.Response) -> str:
    """Extract only the safe OAuth error code from a token endpoint error response."""
    try:
        payload = resp.json()
        if isinstance(payload, dict) and payload.get("error"):
            return str(payload["error"])
    except ValueError:
        pass
    return "unknown_error"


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


async def refresh_oauth_access_token(
    *,
    http_client: httpx2.AsyncClient,
    settings: Settings,
    db: Database,
    lock: asyncio.Lock,
    user_id: int,
    failed_access_token: str | None = None,
) -> str:
    """Refresh a user's Google OAuth access token under a per-user lock.

    Intent:
        Serialize token refreshes per user, honor forced refreshes after HTTP
        401 responses, avoid resurrecting disconnected tokens, and distinguish
        transient token-endpoint failures from revoked grants.
    """
    async with lock:
        latest = await db.get_oauth_tokens(user_id)
        if latest is None:
            raise GoogleHealthAuthError(
                "Google Health account is not connected yet. Use /auth in Telegram to authorize.",
                error_key="not_connected",
            )
        if latest.expires_at > datetime.now(UTC) + timedelta(seconds=30) and (
            failed_access_token is None or latest.access_token != failed_access_token
        ):
            return latest.access_token

        resp: httpx2.Response | None = None
        for attempt in range(2):
            try:
                resp = await http_client.post(
                    GOOGLE_TOKEN_URL,
                    data={
                        "client_id": settings.google_client_id,
                        "client_secret": settings.google_client_secret.get_secret_value(),
                        "refresh_token": latest.refresh_token,
                        "grant_type": "refresh_token",
                    },
                )
            except httpx2.HTTPError as exc:
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                raise GoogleHealthAPIError(
                    0, f"OAuth token endpoint transport error: {exc.__class__.__name__}"
                ) from exc

            if resp.status_code >= 500:
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    continue
                raise GoogleHealthAPIError(
                    resp.status_code,
                    "Temporary error from Google OAuth token endpoint.",
                )
            break

        if resp is None:
            raise GoogleHealthAPIError(500, "Failed to reach Google OAuth token endpoint.")

        if resp.status_code >= 400:
            error_code = extract_oauth_error_code(resp)
            logger.warning(
                "Failed to refresh OAuth access token for user=%s (status=%s, error=%s)",
                user_id,
                resp.status_code,
                error_code,
            )
            raise GoogleHealthAuthError(
                "OAuth session expired or revoked. Use /auth in Telegram to reconnect.",
                error_key="session_expired",
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise GoogleHealthAuthError(
                "OAuth refresh response did not contain valid JSON.",
                error_key="missing_access_token",
            ) from exc
        if not isinstance(data, dict):
            raise GoogleHealthAuthError(
                "OAuth refresh response did not contain a JSON object.",
                error_key="missing_access_token",
            )
        new_access = data.get("access_token")
        if not new_access:
            raise GoogleHealthAuthError(
                "OAuth refresh response did not include access_token.",
                error_key="missing_access_token",
            )

        new_refresh = data.get("refresh_token") or latest.refresh_token
        expires_in = int(data.get("expires_in", 3600))
        scope = str(data.get("scope") or latest.scope)

        await db.save_oauth_tokens(
            user_id,
            access_token=new_access,
            refresh_token=new_refresh,
            expires_in_seconds=expires_in,
            scope=scope,
            reset_refresh_issued_at=bool(data.get("refresh_token")),
        )
        return str(new_access)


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
    except httpx2.HTTPError as exc:
        logger.warning("Google token revocation failed: %s", exc.__class__.__name__)
        return False
    finally:
        if owns_client:
            await client.aclose()
