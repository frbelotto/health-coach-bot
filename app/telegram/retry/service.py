"""Business-agnostic, multi-user in-memory retry queue for transient AI failures."""

import asyncio
import logging
import random
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from app.ai.errors import AIErrorAction, classify_ai_error
from app.i18n.service import I18nLike
from app.observability import (
    ObservabilityHub,
    TelemetryEventType,
    TelemetryStatus,
    bind_user_context,
)
from app.telegram.concurrency import UserLockManager
from app.telegram.messaging import edit_message_safe, replace_or_send_notice
from app.telegram.progress import ProgressTracker
from app.telegram.retry.cards import format_initial_retry_alert, notify_retry_status
from app.telegram.retry.execution import (
    fire_on_terminal,
    run_locked_retry_attempt,
    schedule_or_manual,
    schedule_retry_task,
)
from app.telegram.retry.models import (
    ACTIVE_STATUSES,
    AI_RETRY_DELAYS_SECONDS,
    AI_RETRY_JITTER_RATIO,
    AI_RETRY_MANUAL_TTL_HOURS,
    AI_RETRY_MAX_CONCURRENCY,
    AI_RETRY_MAX_GLOBAL_PENDING,
    AI_RETRY_MAX_PENDING_PER_USER,
    RetryOperation,
    RetryTask,
    RetryTaskStatus,
    TerminalCallback,
)

logger = logging.getLogger(__name__)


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
        observability_hub: ObservabilityHub | None = None,
    ) -> None:
        self.retry_delays = retry_delays
        self.jitter_ratio = jitter_ratio
        self.max_pending_per_user = max_pending_per_user
        self.max_global_pending = max_global_pending
        self.manual_ttl_hours = manual_ttl_hours
        self._rng = rng or random.Random()
        self._tasks: dict[str, RetryTask] = {}
        self.user_locks: UserLockManager = user_locks or UserLockManager()
        self.observability_hub = observability_hub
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

    def _drop_task(self, task: RetryTask, status: RetryTaskStatus) -> TerminalCallback | None:
        on_terminal = task.on_terminal
        self._tasks.pop(task.task_id, None)
        task.status = status
        self._release(task)
        return on_terminal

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
            if t.draft_id is not None and t.status in ACTIVE_STATUSES
        }

    def active_count_for_user(self, telegram_user_id: int) -> int:
        """Count active queued tasks belonging to a specific user."""
        return sum(
            1
            for t in self._tasks.values()
            if t.telegram_user_id == telegram_user_id and t.status in ACTIVE_STATUSES
        )

    def active_count_global(self) -> int:
        """Count all active queued tasks across users."""
        return sum(1 for t in self._tasks.values() if t.status in ACTIVE_STATUSES)

    def get_task(self, task_id: str) -> RetryTask | None:
        """Return a task by ID if still tracked in memory."""
        return self._tasks.get(task_id)

    async def cancel_task(self, task_id: str, telegram_user_id: int) -> bool:
        """Cancel a queued or running task owned by the user and release its captured closure."""
        task = self._tasks.get(task_id)
        if (
            not task
            or task.telegram_user_id != telegram_user_id
            or task.status not in ACTIVE_STATUSES
        ):
            return False
        task.updated_at = datetime.now(UTC)
        self._cancel_running_task(task)
        on_terminal = self._drop_task(task, RetryTaskStatus.CANCELLED)
        await fire_on_terminal(task_id, on_terminal, "cancelled")
        logger.info(
            "[retry:%s] Cancelled %s (user=%s)", task.task_id, task.task_label, telegram_user_id
        )
        return True

    def has_active_task(self, telegram_user_id: int, dedup_key: str) -> bool:
        """Return whether an active retry task already exists for (user, dedup_key)."""
        return any(
            t.telegram_user_id == telegram_user_id
            and t.dedup_key == dedup_key
            and t.status in ACTIVE_STATUSES
            for t in self._tasks.values()
        )

    def cancel_all_for_user(self, telegram_user_id: int) -> int:
        """Cancel and purge all queued tasks for a user (hook for /revoke and /delete_data)."""
        target_ids = [
            tid for tid, t in self._tasks.items() if t.telegram_user_id == telegram_user_id
        ]
        for tid in target_ids:
            task = self._tasks[tid]
            self._cancel_running_task(task)
            self._drop_task(task, RetryTaskStatus.CANCELLED)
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
            task = self._tasks[tid]
            on_terminal = self._drop_task(task, RetryTaskStatus.EXPIRED)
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
        result = await notify_retry_status(
            task,
            bot=bot,
            i18n=i18n,
            text=text,
            parse_mode=parse_mode,
            with_keyboard=with_keyboard,
        )
        if result == "forbidden":
            on_terminal = self._drop_task(task, RetryTaskStatus.CANCELLED)
            await fire_on_terminal(task.task_id, on_terminal, "forbidden")
            return False
        return result == "sent"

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
        on_terminal = self._drop_task(oldest, RetryTaskStatus.EXPIRED)
        await fire_on_terminal(oldest.task_id, on_terminal, "evicted")
        if oldest.status_message_id is not None:
            await edit_message_safe(
                bot,
                chat_id=oldest.chat_id,
                message_id=oldest.status_message_id,
                text=owner_i18n.msg("ai_retry.already_finished"),
                reply_markup=None,
            )
        return True

    def _schedule_rescheduled(
        self,
        task: RetryTask,
        *,
        job_queue: Any,
        delay_seconds: int,
        i18n: I18nLike,
        attempt_label: str | None = None,
    ) -> bool:
        return schedule_or_manual(
            task,
            job_queue=job_queue,
            delay_seconds=self._compute_delay(delay_seconds),
            i18n=i18n,
            execute_task=self.execute_task,
            attempt_label=attempt_label,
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
        """Run an AI operation once and enqueue automatic/manual recovery on transient failures."""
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
                await fire_on_terminal(task_label, on_terminal, "queue_full")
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
            alert_text = format_initial_retry_alert(
                classification,
                initial_status=initial_status,
                retry_delays=self.retry_delays,
                i18n=i18n,
            )
            self._tasks[task.task_id] = task
            if initial_status == RetryTaskStatus.PENDING:
                delay = self._compute_delay(self.retry_delays[0])
                try:
                    schedule_retry_task(
                        task,
                        job_queue=job_queue,
                        delay_seconds=delay,
                        i18n=i18n,
                        execute_task=self.execute_task,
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
            if self.observability_hub is not None:
                await self.observability_hub.emit_telemetry(
                    telegram_user_id=telegram_user_id,
                    event_type=TelemetryEventType.RETRY_QUEUED,
                    status=TelemetryStatus.RETRY_QUEUED,
                    error_kind=classification.kind.value,
                )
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
        """Execute a queued retry task under per-user-then-global concurrency guards."""
        task = self._tasks.get(task_id)
        if not task:
            return "unavailable"
        if requester_user_id is not None and task.telegram_user_id != requester_user_id:
            return "forbidden"
        if task.status == RetryTaskStatus.PROCESSING:
            return "in_progress"
        if task.status not in (RetryTaskStatus.PENDING, RetryTaskStatus.AWAITING_MANUAL):
            return "unavailable"

        async with self.user_locks.acquire(task.telegram_user_id), self._semaphore:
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
            with bind_user_context(task.telegram_user_id, hub=self.observability_hub):
                return await run_locked_retry_attempt(
                    task,
                    tasks=self._tasks,
                    bot=bot,
                    job_queue=job_queue,
                    owner_i18n=task.owner_i18n or i18n,
                    manual_trigger=manual_trigger,
                    retry_delays=self.retry_delays,
                    schedule_or_manual=self._schedule_rescheduled,
                    notify=self._notify_status,
                    drop=self._drop_task,
                )
