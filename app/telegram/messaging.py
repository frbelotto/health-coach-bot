"""Resilient Telegram messaging primitives shared across handlers, jobs, and services."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import timedelta
from typing import Any

from telegram.error import BadRequest, RetryAfter, TelegramError

logger = logging.getLogger(__name__)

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


def parse_retry_after_seconds(retry_after: timedelta | float | int) -> float:
    """Normalize Telegram ``RetryAfter.retry_after`` (``timedelta`` or number) to seconds."""
    if isinstance(retry_after, timedelta):
        return retry_after.total_seconds()
    return float(retry_after)


def _is_not_modified_error(exc: BadRequest) -> bool:
    return "message is not modified" in str(exc).lower()


def _is_reply_target_error(exc: BadRequest) -> bool:
    err = str(exc).lower()
    return "reply" in err or "message to be replied" in err


def _is_html_parse_error(exc: BadRequest) -> bool:
    err = str(exc).lower()
    return any(
        marker in err
        for marker in (
            "can't parse entities",
            "cant parse entities",
            "unsupported start tag",
            "can't find end tag",
            "unexpected end of name token",
        )
    )


async def _send_single_message_safe(
    bot: Any,
    *,
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    reply_to_message_id: int | None = None,
    reply_markup: Any = None,
    disable_notification: bool = False,
    disable_web_page_preview: bool | None = None,
) -> Any:
    """Send a single chunk with independent fallbacks for deleted replies and bad HTML."""
    kwargs: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    if reply_to_message_id is not None:
        kwargs["reply_to_message_id"] = reply_to_message_id
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if disable_notification:
        kwargs["disable_notification"] = True
    if disable_web_page_preview is not None:
        kwargs["disable_web_page_preview"] = disable_web_page_preview

    retried_reply = False
    retried_html = False
    for _ in range(3):
        try:
            return await bot.send_message(**kwargs)
        except BadRequest as exc:
            if (
                not retried_reply
                and "reply_to_message_id" in kwargs
                and _is_reply_target_error(exc)
            ):
                kwargs.pop("reply_to_message_id", None)
                retried_reply = True
                continue
            if (
                not retried_html
                and kwargs.get("parse_mode") == "HTML"
                and _is_html_parse_error(exc)
            ):
                logger.warning(
                    "Telegram rejected HTML message (%s); falling back to plain text.", exc
                )
                kwargs["text"] = html_to_plain_text(text)
                kwargs.pop("parse_mode", None)
                retried_html = True
                continue
            raise
    raise RuntimeError("Exhausted send_message_safe retry attempts unexpectedly.")


async def send_message_safe(
    bot: Any,
    *,
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    reply_to_message_id: int | None = None,
    reply_markup: Any = None,
    disable_notification: bool = False,
    disable_web_page_preview: bool | None = None,
) -> Any:
    """Send a Telegram message with chunking (>4096 chars), reply fallback, and HTML fallback.

    Intent:
        Centralize resilient message delivery across handlers, background jobs,
        and progress bubbles while preserving optional silent delivery.

    Constraints:
        - Only sets ``disable_notification=True`` in the Bot API payload when requested.
        - Re-raises non-recoverable Telegram errors so broadcast/job callers can react.
    """
    if len(text) > TELEGRAM_MAX_MESSAGE_LENGTH:
        effective_text = html_to_plain_text(text) if parse_mode == "HTML" else text
        effective_parse_mode = None if parse_mode == "HTML" else parse_mode
        chunks = split_telegram_text(effective_text, TELEGRAM_MAX_MESSAGE_LENGTH)
        last_sent = None
        for idx, chunk in enumerate(chunks):
            is_first = idx == 0
            is_last = idx == len(chunks) - 1
            last_sent = await _send_single_message_safe(
                bot,
                chat_id=chat_id,
                text=chunk,
                parse_mode=effective_parse_mode,
                reply_to_message_id=reply_to_message_id if is_first else None,
                reply_markup=reply_markup if is_last else None,
                disable_notification=disable_notification,
                disable_web_page_preview=disable_web_page_preview,
            )
        return last_sent

    return await _send_single_message_safe(
        bot,
        chat_id=chat_id,
        text=text,
        parse_mode=parse_mode,
        reply_to_message_id=reply_to_message_id,
        reply_markup=reply_markup,
        disable_notification=disable_notification,
        disable_web_page_preview=disable_web_page_preview,
    )


async def send_with_retry_after(
    bot: Any,
    *,
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    disable_web_page_preview: bool | None = None,
    max_wait_seconds: float = 30.0,
) -> Any:
    """Send a Telegram message, respecting ``RetryAfter`` backoff once when ``<= max_wait_seconds``."""
    kwargs: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    if disable_web_page_preview is not None:
        kwargs["disable_web_page_preview"] = disable_web_page_preview
    try:
        return await send_message_safe(bot, **kwargs)
    except RetryAfter as exc:
        seconds = parse_retry_after_seconds(exc.retry_after)
        if seconds > max_wait_seconds:
            raise
        await asyncio.sleep(max(seconds, 0.1))
        return await send_message_safe(bot, **kwargs)


async def _edit_with_html_fallback(
    edit_callable: Any,
    *,
    safe_text: str,
    safe_parse_mode: str | None,
    kwargs: dict[str, Any],
    context_label: str,
) -> bool:
    """Execute a Telegram message edit with benign-error handling and HTML plain-text fallback."""
    try:
        await edit_callable(text=safe_text, **kwargs)
        return True
    except BadRequest as exc:
        if _is_not_modified_error(exc):
            return True
        if safe_parse_mode == "HTML" and _is_html_parse_error(exc):
            kwargs.pop("parse_mode", None)
            try:
                plain_text = truncate_telegram_text(html_to_plain_text(safe_text))[0]
                await edit_callable(text=plain_text, **kwargs)
                return True
            except BadRequest as retry_exc:
                return _is_not_modified_error(retry_exc)
            except TelegramError:
                return False
        logger.debug("Ignoring benign %s failure: %s", context_label, exc)
        return False
    except TelegramError as exc:
        logger.warning("Failed to %s: %s", context_label, exc)
        return False


async def edit_message_safe(
    bot: Any,
    *,
    chat_id: int,
    message_id: int,
    text: str,
    parse_mode: str | None = None,
    reply_markup: Any = None,
) -> bool:
    """Edit a Telegram message safely, falling back to plain text and ignoring benign errors.

    Intent:
        Allow best-effort in-place updates for progress bubbles and retry cards
        without ever aborting core AI or retry workflows on Telegram errors.

    Constraints:
        - Treats ``Message is not modified`` as success (``True``) without stripping HTML.
        - Returns ``False`` when ``bot`` lacks ``edit_message_text`` or an unrecoverable
          ``TelegramError`` prevents editing.
    """
    if not callable(getattr(bot, "edit_message_text", None)):
        return False
    safe_text, safe_parse_mode = truncate_telegram_text(text, parse_mode=parse_mode)
    kwargs: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "reply_markup": reply_markup,
    }
    if safe_parse_mode:
        kwargs["parse_mode"] = safe_parse_mode
    return await _edit_with_html_fallback(
        bot.edit_message_text,
        safe_text=safe_text,
        safe_parse_mode=safe_parse_mode,
        kwargs=kwargs,
        context_label=f"edit Telegram message {message_id}",
    )


async def edit_query_message_safe(
    query: Any,
    text: str,
    *,
    parse_mode: str | None = None,
    reply_markup: Any = None,
    disable_web_page_preview: bool | None = None,
) -> bool:
    """Safely edit a CallbackQuery message, ignoring ``Message is not modified`` and bad HTML.

    Intent:
        Prevent double-tapped inline buttons or malformed translated HTML from
        raising unhandled ``BadRequest`` exceptions inside callback handlers.
    """
    safe_text, safe_parse_mode = truncate_telegram_text(text, parse_mode=parse_mode)
    kwargs: dict[str, Any] = {}
    if safe_parse_mode:
        kwargs["parse_mode"] = safe_parse_mode
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if disable_web_page_preview is not None:
        kwargs["disable_web_page_preview"] = disable_web_page_preview
    return await _edit_with_html_fallback(
        query.edit_message_text,
        safe_text=safe_text,
        safe_parse_mode=safe_parse_mode,
        kwargs=kwargs,
        context_label="edit callback message",
    )


async def delete_message_safe(
    bot: Any,
    *,
    chat_id: int,
    message_id: int,
) -> bool:
    """Delete a Telegram message on a best-effort basis without raising on API errors.

    Intent:
        Clean up temporary progress bubbles before delivering the final reply
        so users receive at most one push notification.

    Constraints:
        - Never raises ``TelegramError``; returns ``False`` if unavailable or failed.
    """
    if not callable(getattr(bot, "delete_message", None)):
        return False
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        return True
    except BadRequest as exc:
        logger.debug("Ignoring benign Telegram delete failure for message %s: %s", message_id, exc)
        return False
    except TelegramError as exc:
        logger.warning("Failed to delete Telegram message %s: %s", message_id, exc)
        return False


async def answer_callback_safe(
    query: Any,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    """Acknowledge a callback query without aborting on expiry or transient network errors."""
    try:
        if text is not None:
            await query.answer(text, show_alert=show_alert)
        else:
            await query.answer()
    except TelegramError as exc:
        logger.warning("Failed to answer callback query: %s", exc)


async def replace_or_send_notice(
    bot: Any,
    *,
    chat_id: int,
    status_message_id: int | None,
    text: str,
    reply_to_message_id: int | None,
    parse_mode: str | None = None,
    reply_markup: Any = None,
) -> Any:
    """Edit an existing status bubble in-place, falling back to sending a new message."""
    if status_message_id is not None:
        edited = await edit_message_safe(
            bot,
            chat_id=chat_id,
            message_id=status_message_id,
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )
        if edited:
            return True
    return await send_message_safe(
        bot,
        chat_id=chat_id,
        text=text,
        parse_mode=parse_mode,
        reply_to_message_id=reply_to_message_id,
        reply_markup=reply_markup,
    )


async def reply_html_safe(message: Any, html_text: str, **kwargs: Any) -> Any:
    """Send an HTML reply, chunking oversized content and falling back to plain text."""
    if len(html_text) > TELEGRAM_MAX_MESSAGE_LENGTH:
        plain = html_to_plain_text(html_text)
        last_sent = None
        chunks = split_telegram_text(plain, TELEGRAM_MAX_MESSAGE_LENGTH)
        for idx, chunk in enumerate(chunks):
            chunk_kwargs = dict(kwargs)
            if idx < len(chunks) - 1:
                chunk_kwargs.pop("reply_markup", None)
            last_sent = await message.reply_text(chunk, **chunk_kwargs)
        return last_sent
    try:
        return await message.reply_html(html_text, **kwargs)
    except BadRequest as exc:
        if not _is_html_parse_error(exc):
            raise
        logger.warning("Telegram rejected HTML reply (%s); falling back to plain text.", exc)
        return await message.reply_text(html_to_plain_text(html_text), **kwargs)


async def reply_text_for_flow(
    update: Any,
    context: Any,
    text: str,
    *,
    is_retry: bool,
) -> None:
    """Reply safely with chunking (>4096 chars) and fallback when the reply target is deleted."""
    target_msg = getattr(update, "message", None)
    if target_msg is None:
        query = getattr(update, "callback_query", None)
        target_msg = getattr(query, "message", None) if query is not None else None
    bot = getattr(context, "bot", None)
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    if is_retry and bot is not None and chat_id is not None:
        await send_message_safe(
            bot,
            chat_id=chat_id,
            text=text,
            reply_to_message_id=getattr(update.message, "message_id", None),
        )
        return
    if target_msg is not None:
        chunks = split_telegram_text(text, TELEGRAM_MAX_MESSAGE_LENGTH)
        try:
            for chunk in chunks:
                await target_msg.reply_text(chunk)
            return
        except BadRequest as exc:
            if bot is not None and chat_id is not None:
                logger.debug("reply_text failed (%s); falling back to send_message_safe", exc)
                await send_message_safe(bot, chat_id=chat_id, text=text)
                return
            raise
    if bot is not None and chat_id is not None:
        await send_message_safe(bot, chat_id=chat_id, text=text)


async def reply_callback_error_safe(
    context: Any,
    query: Any,
    user_id: int,
    text: str,
    *,
    parse_mode: str | None = None,
) -> None:
    """Reply to a callback's message safely, falling back to bot.send_message if inaccessible."""
    msg = getattr(query, "message", None)
    if msg is not None and callable(getattr(msg, "reply_text", None)):
        try:
            if parse_mode:
                await msg.reply_text(text, parse_mode=parse_mode)
            else:
                await msg.reply_text(text)
            return
        except TelegramError as exc:
            logger.debug("Callback reply_text failed; falling back to send_message_safe: %s", exc)
    bot = getattr(context, "bot", None)
    if bot is not None:
        try:
            await send_message_safe(bot, chat_id=user_id, text=text, parse_mode=parse_mode)
        except TelegramError as exc:
            logger.warning("Failed to deliver callback fallback message: %s", exc)
