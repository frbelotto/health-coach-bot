"""Opt-in Pydantic Logfire setup (L5) with strict privacy and OAuth query scrubbing."""

import logging
import os
from typing import Any

from fastapi import FastAPI

from app import __version__
from app.config import Settings
from app.observability import REDACTED, redact_secrets

logger = logging.getLogger(__name__)

# Beyond Logfire's built-in secret keywords (token/secret/password/api_key),
# generic OAuth callback parameter names must be scrubbed explicitly.
OAUTH_SCRUB_PATTERNS: tuple[str, ...] = (
    "code",
    "state",
    "access_token",
    "refresh_token",
    "client_secret",
    "token_encryption_key",
)


def scrub_logfire_match(match: Any) -> str | None:
    """Scrub matched Logfire span/log values, including OAuth ``code`` and ``state``.

    Intent:
        Ensure generic query-parameter names like ``code`` and ``state`` on
        ``/oauth/callback`` and any URL/string attribute containing credentials
        never leave the host when Logfire is enabled.

    Constraints:
        - Returns ``REDACTED`` whenever a match hits OAuth/secret keys or
          changes under ``redact_secrets``.
    """
    value = getattr(match, "value", None)
    path = getattr(match, "path", ()) or ()
    path_str = ".".join(str(p).lower() for p in path)

    if any(
        token in path_str
        for token in ("oauth", "code", "state", "token", "secret", "password", "authorization")
    ):
        if isinstance(value, str):
            redacted = redact_secrets(value)
            if redacted != value:
                return redacted
        return REDACTED

    if isinstance(value, str):
        redacted = redact_secrets(value)
        if redacted != value:
            return redacted

    return None


def build_logfire_scrubbing_options() -> Any:
    """Build Logfire ``ScrubbingOptions`` with explicit OAuth ``code``/``state`` protection."""
    import logfire

    return logfire.ScrubbingOptions(
        extra_patterns=list(OAUTH_SCRUB_PATTERNS),
        callback=scrub_logfire_match,
    )


def configure_logfire(
    settings: Settings,
    *,
    allow_in_pytest: bool = False,
) -> bool:
    """Initialize opt-in Pydantic Logfire tracing strictly without user content or media.

    Intent:
        Enable production/staging observability with zero overhead and zero
        external traffic when ``LOGFIRE_TOKEN`` is unset or under ``pytest``.

    Constraints:
        - Must remain 100% inert when ``settings.logfire_token`` is ``None``.
        - Must always pass ``InstrumentationSettings(include_content=False,
          include_binary_content=False)`` so prompts, photos, voice notes, and
          health data never leave the server.
    """
    if settings.logfire_token is None:
        return False
    if "PYTEST_CURRENT_TEST" in os.environ and not allow_in_pytest:
        return False

    import logfire
    from pydantic_ai.agent import InstrumentationSettings

    logfire.configure(
        token=settings.logfire_token.get_secret_value(),
        service_name="health-coach-bot",
        service_version=__version__,
        send_to_logfire="if-token-present",
        scrubbing=build_logfire_scrubbing_options(),
    )
    logfire.instrument_pydantic_ai(
        InstrumentationSettings(
            include_content=False,
            include_binary_content=False,
        )
    )
    logger.info("Opt-in Pydantic Logfire enabled (content/binary export disabled).")
    return True


def instrument_fastapi_app(fastapi_app: FastAPI, *, enabled: bool) -> None:
    """Instrument the local FastAPI OAuth app when Logfire is active, excluding ``/healthz``."""
    if not enabled:
        return

    import logfire

    logfire.instrument_fastapi(fastapi_app, excluded_urls="/healthz")
