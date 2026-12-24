from __future__ import annotations

import asyncio
import html
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from telegram.constants import ChatAction
from telegram.error import BadRequest, RetryAfter, TelegramError

logger = logging.getLogger(__name__)

TYPING_INTERVAL_SECONDS: float = 4.0
SLOW_NOTICE_DELAY_SECONDS: float = 15.0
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


def _is_not_modified_error(exc: BadRequest) -> bool:
    return "message is not modified" in str(exc).lower()


def _is_reply_target_error(exc: BadRequest) -> bool:
    err = str(exc).lower()
    return "reply" in err or "message to be replied" in err


def _is_html_parse_error(exc: BadRequest) -> bool:
    err = str(exc).lower()
    if _is_not_modified_error(exc) or _is_reply_target_error(exc):
        return False
    if (
        "message is too long" in err
        or "chat not found" in err
        or "message to edit not found" in err
        or "message can't be edited" in err
    ):
        return False
    return True


async def _send_single_message_safe(
    bot: Any,
    *,
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    reply_to_message_id: int | None = None,
    reply_markup: Any = None,
    disable_notification: bool = False,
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
    )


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
        "text": safe_text,
        "reply_markup": reply_markup,
    }
    if safe_parse_mode:
        kwargs["parse_mode"] = safe_parse_mode
    try:
        await bot.edit_message_text(**kwargs)
        return True
    except BadRequest as exc:
        if _is_not_modified_error(exc):
            return True
        if safe_parse_mode == "HTML" and _is_html_parse_error(exc):
            try:
                kwargs["text"] = truncate_telegram_text(html_to_plain_text(safe_text))[0]
                kwargs.pop("parse_mode", None)
                await bot.edit_message_text(**kwargs)
                return True
            except BadRequest as retry_exc:
                return _is_not_modified_error(retry_exc)
            except TelegramError:
                return False
        logger.debug("Ignoring benign Telegram edit failure for message %s: %s", message_id, exc)
        return False
    except TelegramError as exc:
        logger.warning("Failed to edit Telegram message %s: %s", message_id, exc)
        return False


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
    try:
        await query.edit_message_text(text=safe_text, **kwargs)
        return True
    except BadRequest as exc:
        if _is_not_modified_error(exc):
            return True
        if safe_parse_mode == "HTML" and _is_html_parse_error(exc):
            kwargs.pop("parse_mode", None)
            try:
                plain_text = truncate_telegram_text(html_to_plain_text(safe_text))[0]
                await query.edit_message_text(text=plain_text, **kwargs)
                return True
            except BadRequest as retry_exc:
                return _is_not_modified_error(retry_exc)
            except TelegramError:
                return False
        logger.debug("Ignoring benign callback edit failure: %s", exc)
        return False
    except TelegramError as exc:
        logger.warning("Failed to edit callback message: %s", exc)
        return False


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


async def _send_typing_once(
    send_fn: Callable[[], Awaitable[Any]],
    interval_seconds: float,
) -> float | None:
    """Invoke a single chat-action call and return the next sleep interval (None to stop)."""
    from telegram.error import Forbidden

    try:
        await send_fn()
        return interval_seconds
    except Forbidden:
        logger.debug("Stopping chat action loop: bot is blocked by user.")
        return None
    except RetryAfter as exc:
        raw_wait = exc.retry_after
        wait_s = raw_wait.total_seconds() if isinstance(raw_wait, timedelta) else float(raw_wait)
        logger.warning("Telegram chat action rate-limited; backing off for %.1fs.", wait_s)
        return max(wait_s, interval_seconds)
    except BadRequest as exc:
        if "chat not found" in str(exc).lower():
            logger.debug("Stopping chat action loop: chat not found.")
            return None
        logger.warning("Failed to send chat action: %s", exc)
        return interval_seconds
    except TelegramError as exc:
        logger.warning("Failed to send chat action: %s", exc)
        return interval_seconds
    except Exception as exc:
        logger.warning("Unexpected error sending chat action: %s", exc)
        return interval_seconds


@asynccontextmanager
async def keep_typing(
    bot: Any,
    chat_id: int | None,
    *,
    chat: Any = None,
    interval_seconds: float = TYPING_INTERVAL_SECONDS,
    action: ChatAction = ChatAction.TYPING,
) -> AsyncIterator[None]:
    """Keep a Telegram chat action active until the wrapped block finishes.

    Intent:
        Prevent Telegram's ~5-second typing indicator from expiring during
        longer I/O, Google Health, or LLM operations.

    Constraints:
        - Fires the first action immediately before entering the background loop.
        - Stops cleanly on ``Forbidden`` or missing chats without busy-looping.
        - Always cancels and awaits the background task on exit without masking errors.
    """
    send_fn: Callable[[], Awaitable[Any]] | None = None
    if chat_id is not None and callable(getattr(bot, "send_chat_action", None)):
        send_fn = lambda: bot.send_chat_action(chat_id=chat_id, action=action)  # noqa: E731
    elif callable(getattr(chat, "send_action", None)):
        send_fn = lambda: chat.send_action(action)  # noqa: E731

    if send_fn is None:
        yield
        return

    next_delay = await _send_typing_once(send_fn, interval_seconds)
    if next_delay is None:
        yield
        return

    async def _loop() -> None:
        delay: float | None = next_delay
        while delay is not None:
            await asyncio.sleep(delay)
            delay = await _send_typing_once(send_fn, interval_seconds)

    task = asyncio.create_task(_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("Ignoring error from cancelled typing loop: %s", exc)


class ProgressTracker:
    """Manage a silent progress reply, continuous typing, and slow-response notice.

    Intent:
        Give users immediate, non-intrusive visual feedback for slow AI flows
        and either clean up on completion or hand off the bubble to ``RetryQueueService``.

    Constraints:
        - Best-effort only: Telegram API failures are logged and never abort the caller.
        - Calling ``handoff()`` cancels the slow timer and typing loop and transfers
          ownership of the bubble message ID so ``__aexit__`` will not delete it.
    """

    def __init__(
        self,
        bot: Any,
        chat_id: int | None,
        *,
        initial_text: str,
        slow_text: str | None = None,
        reply_to_message_id: int | None = None,
        parse_mode: str | None = None,
        chat: Any = None,
        typing_interval: float = TYPING_INTERVAL_SECONDS,
        slow_delay: float = SLOW_NOTICE_DELAY_SECONDS,
    ) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._initial_text = initial_text
        self._slow_text = slow_text
        self._reply_to_message_id = reply_to_message_id
        self._parse_mode = parse_mode
        self._chat = chat
        self._typing_interval = typing_interval
        self._slow_delay = slow_delay
        self._message_id: int | None = None
        self._handed_off = False
        self._typing_cm: Any = None
        self._slow_task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> ProgressTracker:
        self._typing_cm = keep_typing(
            self._bot,
            self._chat_id,
            chat=self._chat,
            interval_seconds=self._typing_interval,
        )
        await self._typing_cm.__aenter__()
        try:
            if self._chat_id is not None and callable(getattr(self._bot, "send_message", None)):
                try:
                    sent = await send_message_safe(
                        self._bot,
                        chat_id=self._chat_id,
                        text=self._initial_text,
                        parse_mode=self._parse_mode,
                        reply_to_message_id=self._reply_to_message_id,
                        disable_notification=True,
                    )
                    msg_id = getattr(sent, "message_id", None)
                    if isinstance(msg_id, int):
                        self._message_id = msg_id
                except TelegramError as exc:
                    logger.warning("Failed to send progress message: %s", exc)

            if self._message_id is not None and self._slow_text and self._slow_delay > 0:
                self._slow_task = asyncio.create_task(self._run_slow_notice())
        except BaseException:
            await self._stop_typing()
            raise
        return self

    async def _run_slow_notice(self) -> None:
        try:
            await asyncio.sleep(self._slow_delay)
            if (
                self._handed_off
                or self._message_id is None
                or self._chat_id is None
                or not self._slow_text
            ):
                return
            await edit_message_safe(
                self._bot,
                chat_id=self._chat_id,
                message_id=self._message_id,
                text=self._slow_text,
                parse_mode=self._parse_mode,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Failed to update slow progress notice: %s", exc)

    async def _cancel_slow_task(self) -> None:
        if self._slow_task is not None:
            task = self._slow_task
            self._slow_task = None
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("Ignoring error from cancelled slow notice task: %s", exc)

    async def _stop_typing(self) -> None:
        if self._typing_cm is not None:
            cm = self._typing_cm
            self._typing_cm = None
            await cm.__aexit__(None, None, None)

    async def handoff(self) -> int | None:
        """Stop timers/typing and transfer ownership of the progress bubble ID to a caller."""
        self._handed_off = True
        try:
            await self._cancel_slow_task()
        finally:
            await self._stop_typing()
        return self._message_id

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            await self._cancel_slow_task()
        finally:
            try:
                await self._stop_typing()
            finally:
                if (
                    not self._handed_off
                    and self._message_id is not None
                    and self._chat_id is not None
                ):
                    await delete_message_safe(
                        self._bot,
                        chat_id=self._chat_id,
                        message_id=self._message_id,
                    )
