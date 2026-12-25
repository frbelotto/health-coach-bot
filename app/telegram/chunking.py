"""Telegram message chunking, truncation, and HTML-to-plain-text helpers."""

from __future__ import annotations

import html
import re
from typing import Any

TELEGRAM_MAX_MESSAGE_LENGTH: int = 4096

_A_TAG_RE = re.compile(
    r"""<a\s+href=(["'])([^"']+)\1[^>]*>(.*?)</a>""",
    re.IGNORECASE | re.DOTALL,
)
_ANY_TAG_RE = re.compile(r"<[^>]+>")


def html_to_plain_text(html_text: str) -> str:
    """Convert Telegram HTML into readable plain text while preserving link URLs.

    Intent:
        Provide a deterministic plain-text fallback whenever Telegram rejects
        malformed HTML entities in outbound or edited messages.
    """
    return html.unescape(_ANY_TAG_RE.sub("", _A_TAG_RE.sub(r"\3 (\2)", html_text)))


def split_telegram_text(text: str, max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH) -> list[str]:
    """Split text into chunks that fit within Telegram's 4096-character limit.

    Intent:
        Prevent ``BadRequest: Message is too long`` on long Coach replies,
        30-day Strategy plans, weekly summaries, and ``/users`` listings.

    Constraints:
        - Prefers paragraph (``\\n\\n``), line (``\\n``), and whitespace boundaries.
        - Always returns at least one chunk and preserves full content for plain text.
    """
    if len(text) <= max_length:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_length:
            chunks.append(remaining)
            break
        window = remaining[:max_length]
        split_at = window.rfind("\n\n")
        if split_at <= 0:
            split_at = window.rfind("\n")
        if split_at <= 0:
            split_at = window.rfind(" ")
        if split_at <= 0:
            split_at = max_length
        chunk = remaining[:split_at].rstrip()
        if not chunk:
            chunk = remaining[:max_length]
            split_at = max_length
        chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()
    return chunks or [text[:max_length]]


def truncate_telegram_text(
    text: str,
    *,
    max_length: int = TELEGRAM_MAX_MESSAGE_LENGTH,
    parse_mode: str | None = None,
) -> tuple[str, str | None]:
    """Truncate text for in-place message edits, degrading HTML to plain text if oversized."""
    if len(text) <= max_length:
        return text, parse_mode
    plain = html_to_plain_text(text) if parse_mode == "HTML" else text
    if len(plain) <= max_length:
        return plain, None
    return plain[: max(max_length - 1, 0)].rstrip() + "…", None


def resolve_reply_target(update: Any) -> Any:
    """Return the Telegram message object for either Message or CallbackQuery updates."""
    if getattr(update, "message", None) is not None:
        return update.message
    query = getattr(update, "callback_query", None)
    if query is not None and getattr(query, "message", None) is not None:
        return query.message
    return None
