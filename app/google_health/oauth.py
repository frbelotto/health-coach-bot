"""Shared Google OAuth 2.0 endpoints, scopes, error extraction, and token revocation."""

from __future__ import annotations

import logging

import httpx2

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
