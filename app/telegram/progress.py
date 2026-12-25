import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from types import TracebackType
from typing import Any, Self

from telegram.constants import ChatAction
from telegram.error import BadRequest, RetryAfter, TelegramError

from app.telegram.messaging import (
    delete_message_safe,
    edit_message_safe,
    parse_retry_after_seconds,
    send_message_safe,
)

logger = logging.getLogger(__name__)

TYPING_INTERVAL_SECONDS: float = 4.0
SLOW_NOTICE_DELAY_SECONDS: float = 15.0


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
        wait_s = parse_retry_after_seconds(exc.retry_after)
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

        def _send_bot_action() -> Awaitable[Any]:
            return bot.send_chat_action(chat_id=chat_id, action=action)

        send_fn = _send_bot_action
    elif callable(getattr(chat, "send_action", None)):

        def _send_chat_action() -> Awaitable[Any]:
            return chat.send_action(action)

        send_fn = _send_chat_action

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

    async def __aenter__(self) -> Self:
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

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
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
