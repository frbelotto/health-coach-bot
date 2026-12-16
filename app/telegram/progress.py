from __future__ import annotations

import asyncio
import contextlib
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
    """Send a Telegram message with safe fallback for deleted reply targets and malformed HTML.

    Intent:
        Centralize resilient message delivery across handlers, background jobs,
        and progress bubbles while preserving optional silent delivery.

    Constraints:
        - Only sets ``disable_notification=True`` in the Bot API payload when requested.
        - Re-raises non-recoverable Telegram errors so broadcast/job callers can react.
    """
    kwargs: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    if reply_to_message_id is not None:
        kwargs["reply_to_message_id"] = reply_to_message_id
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if disable_notification:
        kwargs["disable_notification"] = True

    for attempt in range(2):
        try:
            return await bot.send_message(**kwargs)
        except BadRequest as exc:
            err = str(exc).lower()
            if "reply_to_message_id" in kwargs and (
                "reply" in err or "message to be replied" in err
            ):
                kwargs.pop("reply_to_message_id", None)
                continue
            if kwargs.get("parse_mode") == "HTML" and attempt == 0:
                logger.warning(
                    "Telegram rejected HTML message (%s); falling back to plain text.", exc
                )
                kwargs["text"] = html_to_plain_text(text)
                kwargs.pop("parse_mode", None)
                continue
            raise
    return None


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
        - Returns ``False`` when ``bot`` lacks ``edit_message_text`` or any
          ``TelegramError`` prevents editing.
    """
    if not callable(getattr(bot, "edit_message_text", None)):
        return False
    kwargs: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "reply_markup": reply_markup,
    }
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    try:
        await bot.edit_message_text(**kwargs)
        return True
    except BadRequest as exc:
        if parse_mode == "HTML":
            try:
                kwargs["text"] = html_to_plain_text(text)
                kwargs.pop("parse_mode", None)
                await bot.edit_message_text(**kwargs)
                return True
            except TelegramError:
                return False
        logger.debug("Ignoring benign Telegram edit failure for message %s: %s", message_id, exc)
        return False
    except TelegramError as exc:
        logger.warning("Failed to edit Telegram message %s: %s", message_id, exc)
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
) -> float:
    """Invoke a single chat-action call and return the next sleep interval."""
    try:
        await send_fn()
        return interval_seconds
    except RetryAfter as exc:
        raw_wait = exc.retry_after
        wait_s = raw_wait.total_seconds() if isinstance(raw_wait, timedelta) else float(raw_wait)
        logger.warning("Telegram chat action rate-limited; backing off for %.1fs.", wait_s)
        return max(wait_s, interval_seconds)
    except TelegramError as exc:
        logger.warning("Failed to send chat action: %s", exc)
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
        - Tolerates ``RetryAfter`` and ``TelegramError`` without aborting the caller.
        - Always cancels and awaits the background task on exit.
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

    async def _loop() -> None:
        delay = next_delay
        while True:
            await asyncio.sleep(delay)
            delay = await _send_typing_once(send_fn, interval_seconds)

    task = asyncio.create_task(_loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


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

    async def _cancel_slow_task(self) -> None:
        if self._slow_task is not None:
            self._slow_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._slow_task
            self._slow_task = None

    async def _stop_typing(self) -> None:
        if self._typing_cm is not None:
            cm = self._typing_cm
            self._typing_cm = None
            await cm.__aexit__(None, None, None)

    async def handoff(self) -> int | None:
        """Stop timers/typing and transfer ownership of the progress bubble ID to a caller."""
        self._handed_off = True
        await self._cancel_slow_task()
        await self._stop_typing()
        return self._message_id

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self._cancel_slow_task()
        await self._stop_typing()
        if not self._handed_off and self._message_id is not None and self._chat_id is not None:
            await delete_message_safe(
                self._bot,
                chat_id=self._chat_id,
                message_id=self._message_id,
            )
