"""Defensive secret redaction and safe excerpt truncation for logs and diagnostics."""

import re
from collections.abc import Iterable

REDACTED = "[REDACTED]"
_MIN_RUNTIME_SECRET_LEN = 8

_runtime_secrets: set[str] = set()

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Authorization headers and Bearer tokens
    re.compile(r"(?i)(\bauthorization\s*[:=]\s*(?:bearer|basic|token)\s+)[^\s\"'`,;]+"),
    re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    # Telegram Bot API tokens
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"),
    # BYOK LLM provider keys
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9_-]{16,}\b"),
    # Fernet tokens and prefixes
    re.compile(r"fernet:gAAAAA[A-Za-z0-9_-]{20,}=*"),
    re.compile(r"\bgAAAAA[A-Za-z0-9_-]{40,}=*\b"),
    # Sensitive URL query parameters (OAuth code/state, tokens, keys)
    re.compile(
        r"(?i)([?&](?:code|state|access_token|refresh_token|client_secret|api_key|token)=)[^&\s\"'<>]+"
    ),
)

_KEY_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(\bauthorization\s*[:=]\s*(?:bearer|basic|token)\s+)[^\s\"'`,;]+"),
    re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)([?&](?:code|state|access_token|refresh_token|client_secret|api_key|token)=)[^&\s\"'<>]+"
    ),
)


def register_runtime_secrets(secrets: Iterable[str | None]) -> None:
    """Register exact runtime secret strings to scrub before buffering or alerting.

    Intent:
        Ensure known process credentials (Telegram bot token, OAuth client secret,
        Fernet key, Logfire token) are always redacted even if they do not match
        a generic regex prefix.

    Constraints:
        - Empty strings and strings shorter than 8 characters are ignored to
          avoid corrupting ordinary log text.
    """
    for raw in secrets:
        if not raw:
            continue
        cleaned = raw.strip()
        if len(cleaned) >= _MIN_RUNTIME_SECRET_LEN:
            _runtime_secrets.add(cleaned)


def clear_runtime_secrets() -> None:
    """Clear all registered exact runtime secrets (used mainly in tests)."""
    _runtime_secrets.clear()


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub known credential patterns and registered secrets from text.

    Intent:
        Prevent API keys, Telegram tokens, OAuth codes/states, Bearer headers,
        and Fernet tokens from leaking into RAM diagnostic buffers, feedback
        attachments, admin alerts, or external tracing attributes.

    Constraints:
        - Pure with respect to external I/O; safe to call repeatedly (idempotent).
    """
    if not text:
        return text

    scrubbed = text
    candidates = set(_runtime_secrets)
    for secret in extra_secrets:
        if secret and len(secret.strip()) >= _MIN_RUNTIME_SECRET_LEN:
            candidates.add(secret.strip())

    # Replace longest secrets first so overlapping prefixes never leave tails behind.
    for secret in sorted(candidates, key=len, reverse=True):
        if secret in scrubbed:
            scrubbed = scrubbed.replace(secret, REDACTED)

    for pattern in _KEY_VALUE_PATTERNS:
        scrubbed = pattern.sub(rf"\1{REDACTED}", scrubbed)

    for pattern in _SECRET_PATTERNS:
        if pattern in _KEY_VALUE_PATTERNS:
            continue
        scrubbed = pattern.sub(REDACTED, scrubbed)

    return scrubbed


def redact_excerpt(text: str | None, *, max_chars: int = 1500) -> str | None:
    """Redact secrets, strip NUL bytes, and truncate text for diagnostic traces.

    Constraints:
        - ``max_chars`` must be positive; raises ``ValueError`` otherwise.
        - Redaction always runs before truncation so partial secret prefixes
          are not left behind when clipped.
    """
    if max_chars <= 0:
        raise ValueError("max_chars must be a positive integer.")
    if text is None:
        return None
    cleaned = text.replace("\x00", "").strip()
    if not cleaned:
        return None
    redacted = redact_secrets(cleaned)
    if len(redacted) <= max_chars:
        return redacted
    return f"{redacted[: max_chars - 1]}…"
