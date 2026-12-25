from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Forbidden, TelegramError

from app.ai.errors import AIErrorAction, AIErrorKind, classify_ai_error, format_delay_label
from app.i18n.service import I18nService, UserI18nView
from app.telegram.concurrency import UserLockManager
from app.telegram.messaging import (
    edit_message_safe,
    replace_or_send_notice,
    send_message_safe,
)
from app.telegram.progress import ProgressTracker, keep_typing

I18nLike = I18nService | UserI18nView

logger = logging.getLogger(__name__)

AI_RETRY_DELAYS_SECONDS: tuple[int, ...] = (120, 300, 900, 1800, 3600)
AI_RETRY_JITTER_RATIO: float = 0.10
AI_RETRY_MAX_PENDING_PER_USER: int = 5
AI_RETRY_MAX_GLOBAL_PENDING: int = 100
AI_RETRY_MANUAL_TTL_HOURS: int = 24
AI_RETRY_MAX_CONCURRENCY: int = 3

RetryOperation = Callable[[bool], Awaitable[str | None]]
TerminalCallback = Callable[[str], Awaitable[None]]


class RetryTaskStatus(StrEnum):
    """Lifecycle states of a queued AI retry task."""

    PENDING = "pending"
    PROCESSING = "processing"
    AWAITING_MANUAL = "awaiting_manual"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    EXPIRED = "expired"


_ACTIVE_STATUSES: frozenset[RetryTaskStatus] = frozenset(
    {RetryTaskStatus.PENDING, RetryTaskStatus.PROCESSING, RetryTaskStatus.AWAITING_MANUAL}
)


@dataclass(slots=True)
class RetryTask:
    """In-memory handle for a queued AI closure awaiting recovery."""

    task_id: str
    telegram_user_id: int
    chat_id: int
    task_label: str
    original_message_id: int | None
    operation: RetryOperation | None
    dedup_key: str | None = None
    draft_id: int | None = None
    status_message_id: int | None = None
    status: RetryTaskStatus = RetryTaskStatus.PENDING
    attempt_count: int = 0
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    scheduled_job: Any = None
    owner_i18n: I18nLike | None = None
    on_terminal: TerminalCallback | None = None
    running_task: asyncio.Task[Any] | None = None


def build_retry_keyboard(task_id: str, i18n: I18nLike) -> InlineKeyboardMarkup:
    """Build inline buttons allowing the user to retry immediately or cancel a queued request."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    i18n.button("retry_now"), callback_data=f"retry_now:{task_id}"
                ),
                InlineKeyboardButton(
                    i18n.button("cancel_retry"), callback_data=f"cancel_retry:{task_id}"
                ),
            ]
        ]
    )


class RetryQueueService:
    """Business-agnostic, multi-user-ready in-memory retry queue for transient AI failures."""

    def __init__(
        self,
        *,
        retry_delays: tuple[int, ...] = AI_RETRY_DELAYS_SECONDS,
        jitter_ratio: float = AI_RETRY_JITTER_RATIO,
        max_pending_per_user: int = AI_RETRY_MAX_PENDING_PER_USER,
        max_global_pending: int = AI_RETRY_MAX_GLOBAL_PENDING,
        manual_ttl_hours: int = AI_RETRY_MANUAL_TTL_HOURS,
        max_concurrency: int = AI_RETRY_MAX_CONCURRENCY,
        rng: random.Random | None = None,
        user_locks: UserLockManager | None = None,
    ) -> None:
        self.retry_delays = retry_delays
        self.jitter_ratio = jitter_ratio
        self.max_pending_per_user = max_pending_per_user
        self.max_global_pending = max_global_pending
        self.manual_ttl_hours = manual_ttl_hours
        self._rng = rng or random.Random()
        self._tasks: dict[str, RetryTask] = {}
        self.user_locks: UserLockManager = user_locks or UserLockManager()
        self._semaphore = asyncio.Semaphore(max_concurrency)

    def _compute_delay(self, base_seconds: int) -> float:
        if base_seconds <= 0:
            return 0.0
        if self.jitter_ratio <= 0:
            return float(base_seconds)
        return max(
            1.0, base_seconds * (1.0 + self._rng.uniform(-self.jitter_ratio, self.jitter_ratio))
        )

    @staticmethod
    def _clear_scheduled_job(task: RetryTask) -> None:
        if task.scheduled_job is not None:
            try:
                task.scheduled_job.schedule_removal()
            except Exception as exc:
                logger.debug(
                    "[retry:%s] Ignoring error removing scheduled job: %s",
                    task.task_id,
                    exc.__class__.__name__,
                )
            task.scheduled_job = None

    @staticmethod
    def _cancel_running_task(task: RetryTask) -> None:
        running = task.running_task
        if running is not None and not running.done() and running is not asyncio.current_task():
            running.cancel()

    @classmethod
    def _release(cls, task: RetryTask) -> None:
        task.operation = None
        task.on_terminal = None
        task.running_task = None
        cls._clear_scheduled_job(task)

    async def shutdown(self) -> None:
        """Cancel all pending retry jobs and release captured closures during shutdown."""
        for task in list(self._tasks.values()):
            task.status = RetryTaskStatus.CANCELLED
            self._cancel_running_task(task)
            self._release(task)
        self._tasks.clear()

    def protected_draft_ids(self) -> set[int]:
        """Return meal draft IDs that must not expire while a queued refinement is pending."""
        return {
            t.draft_id
            for t in self._tasks.values()
            if t.draft_id is not None and t.status in _ACTIVE_STATUSES
        }

    def active_count_for_user(self, telegram_user_id: int) -> int:
        """Count active queued tasks belonging to a specific user."""
        return sum(
            1
            for t in self._tasks.values()
            if t.telegram_user_id == telegram_user_id and t.status in _ACTIVE_STATUSES
        )

    def active_count_global(self) -> int:
        """Count all active queued tasks across users."""
        return sum(1 for t in self._tasks.values() if t.status in _ACTIVE_STATUSES)

    def get_task(self, task_id: str) -> RetryTask | None:
        """Return a task by ID if still tracked in memory."""
        return self._tasks.get(task_id)

    async def cancel_task(self, task_id: str, telegram_user_id: int) -> bool:
        """Cancel a queued or running task owned by the user and release its captured closure."""
        task = self._tasks.get(task_id)
        if (
            not task
            or task.telegram_user_id != telegram_user_id
            or task.status not in _ACTIVE_STATUSES
        ):
            return False
        on_terminal = task.on_terminal
        task.status = RetryTaskStatus.CANCELLED
        task.updated_at = datetime.now(UTC)
        self._cancel_running_task(task)
        self._release(task)
        self._tasks.pop(task_id, None)
        if on_terminal is not None:
            try:
                await on_terminal("cancelled")
            except Exception:
                logger.exception("[retry:%s] Failed in on_terminal(cancelled)", task_id)
        logger.info(
            "[retry:%s] Cancelled %s (user=%s)", task.task_id, task.task_label, telegram_user_id
        )
        return True

    def has_active_task(self, telegram_user_id: int, dedup_key: str) -> bool:
        """Return whether an active retry task already exists for (user, dedup_key)."""
        return any(
            t.telegram_user_id == telegram_user_id
            and t.dedup_key == dedup_key
            and t.status in _ACTIVE_STATUSES
            for t in self._tasks.values()
        )

    def cancel_all_for_user(self, telegram_user_id: int) -> int:
        """Cancel and purge all queued tasks for a user (hook for /revoke and /delete_data)."""
        target_ids = [
            tid for tid, t in self._tasks.items() if t.telegram_user_id == telegram_user_id
        ]
        for tid in target_ids:
            task = self._tasks.pop(tid)
            task.status = RetryTaskStatus.CANCELLED
            self._cancel_running_task(task)
            self._release(task)
        self.user_locks.discard(telegram_user_id)
        return len(target_ids)

    def purge_expired_manual_tasks(self, *, now: datetime | None = None) -> list[RetryTask]:
        """Remove AWAITING_MANUAL tasks older than manual_ttl_hours and return them."""
        cutoff = (now or datetime.now(UTC)) - timedelta(hours=self.manual_ttl_hours)
        expired_ids = [
            tid
            for tid, t in self._tasks.items()
            if t.status == RetryTaskStatus.AWAITING_MANUAL and t.updated_at <= cutoff
        ]
        purged: list[RetryTask] = []
        for tid in expired_ids:
            task = self._tasks.pop(tid)
            on_terminal = task.on_terminal
            task.status = RetryTaskStatus.EXPIRED
            self._release(task)
            task.on_terminal = on_terminal
            purged.append(task)
        return purged

    async def _notify_status(
        self,
        task: RetryTask,
        *,
        bot: Any,
        i18n: I18nLike,
        text: str,
        parse_mode: str | None = "HTML",
        with_keyboard: bool = False,
    ) -> bool:
        markup = build_retry_keyboard(task.task_id, i18n) if with_keyboard else None
        if task.status_message_id is not None:
            edited = await edit_message_safe(
                bot,
                chat_id=task.chat_id,
                message_id=task.status_message_id,
                text=text,
                parse_mode=parse_mode,
                reply_markup=markup,
            )
            if edited:
                return True
        try:
            sent = await send_message_safe(
                bot,
                chat_id=task.chat_id,
                text=text,
                parse_mode=parse_mode,
                reply_to_message_id=task.original_message_id,
                reply_markup=markup,
            )
        except Forbidden:
            logger.info(
                "[retry:%s] Bot blocked by user=%s; purging task.",
                task.task_id,
                task.telegram_user_id,
            )
            on_terminal = task.on_terminal
            self._tasks.pop(task.task_id, None)
            task.status = RetryTaskStatus.CANCELLED
            self._release(task)
            if on_terminal is not None:
                try:
                    await on_terminal("forbidden")
                except Exception:
                    logger.exception("[retry:%s] Failed in on_terminal(forbidden)", task.task_id)
            return False
        except TelegramError as exc:
            logger.warning(
                "[retry:%s] Failed to deliver retry status message: %s", task.task_id, exc
            )
            return False
        if sent and getattr(sent, "message_id", None) is not None:
            task.status_message_id = sent.message_id
        return True

    async def _evict_oldest_manual(
        self,
        *,
        bot: Any,
        i18n: I18nLike,
        telegram_user_id: int | None = None,
    ) -> bool:
        candidates = [
            t
            for t in self._tasks.values()
            if t.status == RetryTaskStatus.AWAITING_MANUAL
            and (telegram_user_id is None or t.telegram_user_id == telegram_user_id)
        ]
        if not candidates:
            return False
        oldest = min(candidates, key=lambda t: t.updated_at)
        owner_i18n = oldest.owner_i18n or i18n
        on_terminal = oldest.on_terminal
        oldest.status = RetryTaskStatus.EXPIRED
        self._release(oldest)
        self._tasks.pop(oldest.task_id, None)
        if on_terminal is not None:
            try:
                await on_terminal("evicted")
            except Exception:
                logger.exception("[retry:%s] Failed in on_terminal(evicted)", oldest.task_id)
        if oldest.status_message_id is not None:
            await edit_message_safe(
                bot,
                chat_id=oldest.chat_id,
                message_id=oldest.status_message_id,
                text=owner_i18n.msg("ai_retry.already_finished"),
                reply_markup=None,
            )
        return True

    def _schedule_task(
        self, task: RetryTask, *, job_queue: Any, delay_seconds: float, i18n: I18nLike
    ) -> None:
        if job_queue is None:
            logger.warning("JobQueue unavailable; retry %s will remain manual.", task.task_id)
            task.status = RetryTaskStatus.AWAITING_MANUAL
            return

        async def _retry_callback(context: Any) -> None:
            await self.execute_task(
                task.task_id,
                bot=context.bot,
                job_queue=context.job_queue,
                i18n=i18n,
                manual_trigger=False,
            )

        task.scheduled_job = job_queue.run_once(
            _retry_callback,
            when=delay_seconds,
            name=f"ai_retry:{task.task_id}",
        )

    async def run_with_retry(
        self,
        *,
        operation: RetryOperation,
        bot: Any,
        job_queue: Any,
        i18n: I18nLike,
        telegram_user_id: int,
        chat_id: int,
        task_label: str,
        original_message_id: int | None = None,
        dedup_key: str | None = None,
        draft_id: int | None = None,
        progress: ProgressTracker | None = None,
        on_terminal: TerminalCallback | None = None,
    ) -> bool:
        """Run an AI operation once and enqueue automatic/manual recovery on transient failures.

        Intent:
            Execute the initial AI operation and, on recoverable errors, adopt any
            active progress bubble into a retry status card without duplicate messages.

        Constraints:
            - Permanent failures re-raise untouched so the caller cleans up progress.
            - Returns True if the initial call succeeded, False if queued/notified.
        """
        try:
            await operation(False)
            return True
        except Exception as exc:
            classification = classify_ai_error(exc)
            if classification.action == AIErrorAction.NONE:
                raise

            logger.warning(
                "AI %s failure for %s (user=%s): %s",
                classification.kind,
                task_label,
                telegram_user_id,
                classification.log_summary,
            )

            initial_status_id = await progress.handoff() if progress is not None else None

            if dedup_key and self.has_active_task(telegram_user_id, dedup_key):
                await replace_or_send_notice(
                    bot,
                    chat_id=chat_id,
                    status_message_id=initial_status_id,
                    text=i18n.msg("ai_retry.already_queued"),
                    reply_to_message_id=original_message_id,
                )
                return False

            capacity_full = self.active_count_for_user(
                telegram_user_id
            ) >= self.max_pending_per_user and not await self._evict_oldest_manual(
                bot=bot, i18n=i18n, telegram_user_id=telegram_user_id
            )
            if not capacity_full and self.active_count_global() >= self.max_global_pending:
                capacity_full = not await self._evict_oldest_manual(bot=bot, i18n=i18n)
            if capacity_full:
                await replace_or_send_notice(
                    bot,
                    chat_id=chat_id,
                    status_message_id=initial_status_id,
                    text=i18n.msg("ai_retry.queue_full"),
                    reply_to_message_id=original_message_id,
                )
                if on_terminal is not None:
                    try:
                        await on_terminal("queue_full")
                    except Exception:
                        logger.exception(
                            "[retry] Failed in on_terminal(queue_full) for %s (user=%s)",
                            task_label,
                            telegram_user_id,
                        )
                return False

            can_auto_retry = (
                classification.action == AIErrorAction.AUTO_RETRY
                and bool(self.retry_delays)
                and job_queue is not None
            )
            initial_status = (
                RetryTaskStatus.PENDING if can_auto_retry else RetryTaskStatus.AWAITING_MANUAL
            )
            task = RetryTask(
                task_id=uuid.uuid4().hex[:12],
                telegram_user_id=telegram_user_id,
                chat_id=chat_id,
                task_label=task_label,
                original_message_id=original_message_id,
                operation=operation,
                dedup_key=dedup_key,
                draft_id=draft_id,
                status_message_id=initial_status_id,
                status=initial_status,
                owner_i18n=i18n,
                on_terminal=on_terminal,
            )
            reason_text = i18n.msg(f"ai_retry.reason.{classification.kind}")
            if initial_status == RetryTaskStatus.PENDING:
                alert_text = i18n.msg(
                    "ai_retry.scheduled",
                    reason=reason_text,
                    first_delay=format_delay_label(self.retry_delays[0]),
                    max_attempts=len(self.retry_delays),
                )
            elif classification.action == AIErrorAction.MANUAL_RETRY:
                alert_text = i18n.msg("ai_retry.quota_exceeded", reason=reason_text)
            else:
                alert_text = i18n.msg(
                    "ai_retry.exhausted_manual",
                    max_attempts=len(self.retry_delays),
                )
            self._tasks[task.task_id] = task
            if initial_status == RetryTaskStatus.PENDING:
                delay = self._compute_delay(self.retry_delays[0])
                try:
                    self._schedule_task(
                        task,
                        job_queue=job_queue,
                        delay_seconds=delay,
                        i18n=i18n,
                    )
                except Exception:
                    self._tasks.pop(task.task_id, None)
                    self._release(task)
                    raise
                logger.info(
                    "[retry:%s] Queued %s (user=%s) — attempt 1/%s scheduled in %ds",
                    task.task_id,
                    task.task_label,
                    telegram_user_id,
                    len(self.retry_delays),
                    round(delay),
                )
            else:
                logger.info(
                    "[retry:%s] Paused %s in awaiting_manual (user=%s, reason=%s)",
                    task.task_id,
                    task.task_label,
                    telegram_user_id,
                    classification.kind,
                )
            await self._notify_status(task, bot=bot, i18n=i18n, text=alert_text, with_keyboard=True)
            return False

    async def execute_task(
        self,
        task_id: str,
        *,
        bot: Any,
        job_queue: Any,
        i18n: I18nLike,
        manual_trigger: bool = False,
        requester_user_id: int | None = None,
    ) -> str:
        """Execute a queued retry task under per-user-then-global concurrency guards.

        Returns:
            ``"started"`` when executed, ``"forbidden"`` when caller does not own
            the task, ``"in_progress"`` when already running, or ``"unavailable"``
            when finished/cancelled/missing.
        """
        task = self._tasks.get(task_id)
        if not task:
            return "unavailable"
        if requester_user_id is not None and task.telegram_user_id != requester_user_id:
            return "forbidden"
        if task.status == RetryTaskStatus.PROCESSING:
            return "in_progress"
        if task.status not in (
            RetryTaskStatus.PENDING,
            RetryTaskStatus.AWAITING_MANUAL,
        ):
            return "unavailable"

        target_user_id = task.telegram_user_id
        async with self.user_locks.acquire(target_user_id), self._semaphore:
            task = self._tasks.get(task_id)
            if not task:
                return "unavailable"
            if requester_user_id is not None and task.telegram_user_id != requester_user_id:
                return "forbidden"
            if task.status == RetryTaskStatus.PROCESSING:
                return "in_progress"
            if task.operation is None or task.status not in (
                RetryTaskStatus.PENDING,
                RetryTaskStatus.AWAITING_MANUAL,
            ):
                return "unavailable"

            self._clear_scheduled_job(task)

            task.status = RetryTaskStatus.PROCESSING
            task.updated_at = datetime.now(UTC)
            owner_i18n = task.owner_i18n or i18n
            mode = "manual" if manual_trigger else "auto"
            logger.info(
                "[retry:%s] Starting %s retry %s/%s for %s (user=%s)",
                task.task_id,
                mode,
                task.attempt_count + 1,
                len(self.retry_delays),
                task.task_label,
                task.telegram_user_id,
            )
            started = time.monotonic()

            status_key = "ai_retry.retrying_now" if manual_trigger else "ai_retry.retrying_attempt"
            status_kwargs = (
                {}
                if manual_trigger
                else {"attempt": task.attempt_count + 1, "max_attempts": len(self.retry_delays)}
            )
            await self._notify_status(
                task,
                bot=bot,
                i18n=owner_i18n,
                text=owner_i18n.msg(status_key, **status_kwargs),
                parse_mode=None,
                with_keyboard=False,
            )

            if task.task_id not in self._tasks or task.status != RetryTaskStatus.PROCESSING:
                return "unavailable"

            try:
                task.running_task = asyncio.current_task()
                async with keep_typing(bot, task.chat_id):
                    outcome = await task.operation(True)
            except asyncio.CancelledError:
                if task.task_id in self._tasks and task.status == RetryTaskStatus.PROCESSING:
                    task.status = RetryTaskStatus.AWAITING_MANUAL
                    task.updated_at = datetime.now(UTC)
                raise
            except Exception as exc:
                await self._handle_retry_exception(
                    task,
                    exc=exc,
                    bot=bot,
                    job_queue=job_queue,
                    i18n=owner_i18n,
                    manual_trigger=manual_trigger,
                )
                return "started"
            else:
                if task.task_id in self._tasks and task.status == RetryTaskStatus.PROCESSING:
                    self._tasks.pop(task.task_id, None)
                    task.status = RetryTaskStatus.COMPLETED
                    self._release(task)
                    elapsed = time.monotonic() - started
                    if outcome == "draft_inactive":
                        logger.info(
                            "[retry:%s] Closed %s (draft_inactive) in %.1fs (user=%s)",
                            task.task_id,
                            task.task_label,
                            elapsed,
                            task.telegram_user_id,
                        )
                    else:
                        logger.info(
                            "[retry:%s] Recovered %s in %.1fs (user=%s)",
                            task.task_id,
                            task.task_label,
                            elapsed,
                            task.telegram_user_id,
                        )
                    key = (
                        "ai_retry.draft_no_longer_active"
                        if outcome == "draft_inactive"
                        else "ai_retry.resolved"
                    )
                    await self._notify_status(
                        task, bot=bot, i18n=owner_i18n, text=owner_i18n.msg(key), parse_mode=None
                    )
                return "started"
            finally:
                task.running_task = None
                if task.task_id in self._tasks and task.status == RetryTaskStatus.PROCESSING:
                    task.status = RetryTaskStatus.AWAITING_MANUAL
                    task.updated_at = datetime.now(UTC)

    async def _handle_retry_exception(
        self,
        task: RetryTask,
        *,
        exc: BaseException,
        bot: Any,
        job_queue: Any,
        i18n: I18nService,
        manual_trigger: bool,
    ) -> None:
        if task.task_id not in self._tasks or task.status != RetryTaskStatus.PROCESSING:
            return
        classification = classify_ai_error(exc)
        task.updated_at = datetime.now(UTC)

        if classification.action == AIErrorAction.AUTO_RETRY and self.retry_delays:
            if manual_trigger:
                task.attempt_count = 0
                task.status = RetryTaskStatus.PENDING
                logger.warning(
                    "Manual retry %s (%s) hit %s; re-entering auto-retry: %s",
                    task.task_id,
                    task.task_label,
                    classification.kind,
                    classification.log_summary,
                )
                try:
                    self._schedule_task(
                        task,
                        job_queue=job_queue,
                        delay_seconds=self._compute_delay(self.retry_delays[0]),
                        i18n=i18n,
                    )
                except Exception as sched_exc:
                    logger.warning(
                        "Failed to schedule auto-retry for %s (%s); keeping manual: %s",
                        task.task_id,
                        task.task_label,
                        sched_exc.__class__.__name__,
                    )
                    task.status = RetryTaskStatus.AWAITING_MANUAL
                if task.status == RetryTaskStatus.PENDING:
                    text = i18n.msg(
                        "ai_retry.scheduled",
                        reason=i18n.msg(f"ai_retry.reason.{classification.kind}"),
                        first_delay=format_delay_label(self.retry_delays[0]),
                        max_attempts=len(self.retry_delays),
                    )
                else:
                    text = i18n.msg(
                        "ai_retry.exhausted_manual",
                        max_attempts=len(self.retry_delays),
                    )
                await self._notify_status(
                    task,
                    bot=bot,
                    i18n=i18n,
                    text=text,
                    with_keyboard=True,
                )
                return

            task.attempt_count += 1
            if task.attempt_count < len(self.retry_delays):
                task.status = RetryTaskStatus.PENDING
                next_delay = self.retry_delays[task.attempt_count]
                logger.warning(
                    "AI retry %s/%s failed for %s (%s): %s. Next in %ss.",
                    task.attempt_count,
                    len(self.retry_delays),
                    task.task_id,
                    task.task_label,
                    classification.log_summary,
                    next_delay,
                )
                try:
                    self._schedule_task(
                        task,
                        job_queue=job_queue,
                        delay_seconds=self._compute_delay(next_delay),
                        i18n=i18n,
                    )
                except Exception as sched_exc:
                    logger.warning(
                        "Failed to schedule auto-retry %s/%s for %s (%s); keeping manual: %s",
                        task.attempt_count,
                        len(self.retry_delays),
                        task.task_id,
                        task.task_label,
                        sched_exc.__class__.__name__,
                    )
                    task.status = RetryTaskStatus.AWAITING_MANUAL
                if task.status == RetryTaskStatus.PENDING:
                    text = i18n.msg(
                        "ai_retry.retry_failed_rescheduled",
                        attempt=task.attempt_count,
                        max_attempts=len(self.retry_delays),
                        reason=i18n.msg(f"ai_retry.reason.{classification.kind}"),
                        next_delay=format_delay_label(next_delay),
                    )
                else:
                    text = i18n.msg(
                        "ai_retry.exhausted_manual",
                        max_attempts=len(self.retry_delays),
                    )
                await self._notify_status(
                    task,
                    bot=bot,
                    i18n=i18n,
                    text=text,
                    with_keyboard=True,
                )
                return

            task.status = RetryTaskStatus.AWAITING_MANUAL
            logger.warning(
                "AI auto-retries exhausted (%s/%s) for %s (%s): %s",
                task.attempt_count,
                len(self.retry_delays),
                task.task_id,
                task.task_label,
                classification.log_summary,
            )
            await self._notify_status(
                task,
                bot=bot,
                i18n=i18n,
                text=i18n.msg("ai_retry.exhausted_manual", max_attempts=len(self.retry_delays)),
                with_keyboard=True,
            )
            return

        if classification.action == AIErrorAction.MANUAL_RETRY:
            task.status = RetryTaskStatus.AWAITING_MANUAL
            logger.warning(
                "AI retry %s (%s) hit quota limit; awaiting manual retry: %s",
                task.task_id,
                task.task_label,
                classification.log_summary,
            )
            await self._notify_status(
                task,
                bot=bot,
                i18n=i18n,
                text=i18n.msg(
                    "ai_retry.quota_exceeded",
                    reason=i18n.msg("ai_retry.reason.quota_exceeded"),
                ),
                with_keyboard=True,
            )
            return

        logger.exception("Permanent error during AI retry %s (%s)", task.task_id, task.task_label)
        on_terminal = task.on_terminal
        self._tasks.pop(task.task_id, None)
        task.status = RetryTaskStatus.FAILED
        self._release(task)
        if on_terminal is not None:
            try:
                await on_terminal("failed")
            except Exception:
                logger.exception("[retry:%s] Failed in on_terminal(failed)", task.task_id)
        err_key = (
            "llm.invalid_key_runtime"
            if classification.kind == AIErrorKind.INVALID_API_KEY
            else "ai_retry.permanent_failed"
        )
        await self._notify_status(
            task,
            bot=bot,
            i18n=i18n,
            text=i18n.msg(err_key),
        )
