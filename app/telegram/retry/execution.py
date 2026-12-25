"""Execution and failure-recovery helpers for queued AI retry tasks."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.ai.errors import AIErrorAction, AIErrorKind, classify_ai_error
from app.i18n.service import I18nLike
from app.observability import TelemetryEventType, TelemetryStatus, current_observability_hub
from app.telegram.progress import keep_typing
from app.telegram.retry.cards import (
    format_rescheduled_alert,
    format_retry_outcome_text,
    format_retry_progress_text,
)
from app.telegram.retry.models import RetryTask, RetryTaskStatus, TerminalCallback

logger = logging.getLogger(__name__)

type NotifyFn = Callable[..., Awaitable[bool]]
type ExecuteFn = Callable[..., Awaitable[str]]
type ScheduleFn = Callable[..., bool]
type DropFn = Callable[[RetryTask, RetryTaskStatus], TerminalCallback | None]


async def fire_on_terminal(
    task_id: str,
    on_terminal: TerminalCallback | None,
    reason: str,
) -> None:
    """Invoke a retry task's terminal callback safely without propagating errors."""
    if on_terminal is None:
        return
    try:
        await on_terminal(reason)
    except Exception:
        logger.exception("[retry:%s] Failed in on_terminal(%s)", task_id, reason)


def schedule_retry_task(
    task: RetryTask,
    *,
    job_queue: Any,
    delay_seconds: float,
    i18n: I18nLike,
    execute_task: ExecuteFn,
) -> None:
    """Schedule a one-shot JobQueue callback for an automatic retry attempt."""
    if job_queue is None:
        logger.warning("JobQueue unavailable; retry %s will remain manual.", task.task_id)
        task.status = RetryTaskStatus.AWAITING_MANUAL
        return

    async def _retry_callback(context: Any) -> None:
        await execute_task(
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


def schedule_or_manual(
    task: RetryTask,
    *,
    job_queue: Any,
    delay_seconds: float,
    i18n: I18nLike,
    execute_task: ExecuteFn,
    attempt_label: str | None = None,
) -> bool:
    """Attempt to schedule auto-retry, falling back cleanly to AWAITING_MANUAL on error."""
    task.status = RetryTaskStatus.PENDING
    try:
        schedule_retry_task(
            task,
            job_queue=job_queue,
            delay_seconds=delay_seconds,
            i18n=i18n,
            execute_task=execute_task,
        )
    except Exception as sched_exc:
        suffix = f" {attempt_label}" if attempt_label else ""
        logger.warning(
            "Failed to schedule auto-retry%s for %s (%s); keeping manual: %s",
            suffix,
            task.task_id,
            task.task_label,
            sched_exc.__class__.__name__,
        )
        task.status = RetryTaskStatus.AWAITING_MANUAL
        return False
    return task.status == RetryTaskStatus.PENDING


async def handle_retry_exception(
    task: RetryTask,
    *,
    tasks: dict[str, RetryTask],
    exc: BaseException,
    bot: Any,
    job_queue: Any,
    i18n: I18nLike,
    manual_trigger: bool,
    retry_delays: tuple[int, ...],
    schedule_or_manual: ScheduleFn,
    notify: NotifyFn,
    drop: DropFn,
) -> None:
    """Classify an exception from a retry run and reschedule, pause, or fail the task."""
    if task.task_id not in tasks or task.status != RetryTaskStatus.PROCESSING:
        return
    classification = classify_ai_error(exc)
    task.updated_at = datetime.now(UTC)
    max_attempts = len(retry_delays)

    if classification.action == AIErrorAction.AUTO_RETRY and retry_delays:
        if manual_trigger:
            task.attempt_count = 0
            next_delay = retry_delays[0]
            scheduled = schedule_or_manual(
                task,
                job_queue=job_queue,
                delay_seconds=next_delay,
                i18n=i18n,
            )
            if scheduled:
                logger.warning(
                    "Manual retry %s (%s) hit %s; re-entered auto-retry (next in %ss): %s",
                    task.task_id,
                    task.task_label,
                    classification.kind,
                    next_delay,
                    classification.log_summary,
                )
        else:
            task.attempt_count += 1
            if task.attempt_count >= max_attempts:
                task.status = RetryTaskStatus.AWAITING_MANUAL
                logger.warning(
                    "AI auto-retries exhausted (%s/%s) for %s (%s): %s",
                    task.attempt_count,
                    max_attempts,
                    task.task_id,
                    task.task_label,
                    classification.log_summary,
                )
                await notify(
                    task,
                    bot=bot,
                    i18n=i18n,
                    text=i18n.msg("ai_retry.exhausted_manual", max_attempts=max_attempts),
                    with_keyboard=True,
                )
                return
            next_delay = retry_delays[task.attempt_count]
            scheduled = schedule_or_manual(
                task,
                job_queue=job_queue,
                delay_seconds=next_delay,
                i18n=i18n,
                attempt_label=f"{task.attempt_count}/{max_attempts}",
            )
            if scheduled:
                logger.warning(
                    "AI retry %s/%s failed for %s (%s): %s. Next in %ss.",
                    task.attempt_count,
                    max_attempts,
                    task.task_id,
                    task.task_label,
                    classification.log_summary,
                    next_delay,
                )

        text = format_rescheduled_alert(
            classification,
            scheduled=scheduled,
            manual_trigger=manual_trigger,
            attempt_count=task.attempt_count,
            max_attempts=max_attempts,
            delay_seconds=next_delay,
            i18n=i18n,
        )
        await notify(task, bot=bot, i18n=i18n, text=text, with_keyboard=True)
        return

    if classification.action == AIErrorAction.MANUAL_RETRY:
        task.status = RetryTaskStatus.AWAITING_MANUAL
        logger.warning(
            "AI retry %s (%s) hit quota limit; awaiting manual retry: %s",
            task.task_id,
            task.task_label,
            classification.log_summary,
        )
        await notify(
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

    logger.error(
        "Permanent error during AI retry %s (%s)",
        task.task_id,
        task.task_label,
        exc_info=exc,
    )
    on_terminal = drop(task, RetryTaskStatus.FAILED)
    await fire_on_terminal(task.task_id, on_terminal, "failed")
    hub = current_observability_hub.get()
    if hub is not None:
        await hub.emit_telemetry(
            telegram_user_id=task.telegram_user_id,
            event_type=TelemetryEventType.RETRY_FAILED,
            status=TelemetryStatus.ERROR,
            error_kind=classification.kind.value,
        )
    err_key = (
        "llm.invalid_key_runtime"
        if classification.kind == AIErrorKind.INVALID_API_KEY
        else "ai_retry.permanent_failed"
    )
    await notify(task, bot=bot, i18n=i18n, text=i18n.msg(err_key))


async def run_locked_retry_attempt(
    task: RetryTask,
    *,
    tasks: dict[str, RetryTask],
    bot: Any,
    job_queue: Any,
    owner_i18n: I18nLike,
    manual_trigger: bool,
    retry_delays: tuple[int, ...],
    schedule_or_manual: ScheduleFn,
    notify: NotifyFn,
    drop: DropFn,
) -> str:
    """Execute one retry attempt while the caller holds user and global concurrency guards."""
    max_attempts = len(retry_delays)
    task.status = RetryTaskStatus.PROCESSING
    task.updated_at = datetime.now(UTC)
    logger.info(
        "[retry:%s] Starting %s retry %s/%s for %s (user=%s)",
        task.task_id,
        "manual" if manual_trigger else "auto",
        task.attempt_count + 1,
        max_attempts,
        task.task_label,
        task.telegram_user_id,
    )
    started = time.monotonic()
    await notify(
        task,
        bot=bot,
        i18n=owner_i18n,
        text=format_retry_progress_text(
            task,
            max_attempts=max_attempts,
            manual_trigger=manual_trigger,
            i18n=owner_i18n,
        ),
        parse_mode=None,
        with_keyboard=False,
    )
    if task.task_id not in tasks or task.status != RetryTaskStatus.PROCESSING:
        return "unavailable"

    if task.operation is None:
        return "unavailable"
    try:
        task.running_task = asyncio.current_task()
        async with keep_typing(bot, task.chat_id):
            outcome = await task.operation(True)
    except asyncio.CancelledError:
        if task.task_id in tasks and task.status == RetryTaskStatus.PROCESSING:
            task.status = RetryTaskStatus.AWAITING_MANUAL
            task.updated_at = datetime.now(UTC)
        raise
    except Exception as exc:
        await handle_retry_exception(
            task,
            tasks=tasks,
            exc=exc,
            bot=bot,
            job_queue=job_queue,
            i18n=owner_i18n,
            manual_trigger=manual_trigger,
            retry_delays=retry_delays,
            schedule_or_manual=schedule_or_manual,
            notify=notify,
            drop=drop,
        )
        return "started"
    else:
        if task.task_id in tasks and task.status == RetryTaskStatus.PROCESSING:
            drop(task, RetryTaskStatus.COMPLETED)
            elapsed = time.monotonic() - started
            if outcome in ("draft_inactive", "weekly_aborted"):
                logger.info(
                    "[retry:%s] Closed %s (%s) in %.1fs (user=%s)",
                    task.task_id,
                    task.task_label,
                    outcome,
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
                hub = current_observability_hub.get()
                if hub is not None:
                    await hub.emit_telemetry(
                        telegram_user_id=task.telegram_user_id,
                        event_type=TelemetryEventType.RETRY_RECOVERED,
                        status=TelemetryStatus.OK,
                        latency_ms=round(elapsed * 1000),
                    )
            await notify(
                task,
                bot=bot,
                i18n=owner_i18n,
                text=format_retry_outcome_text(outcome, i18n=owner_i18n),
                parse_mode=None,
            )
        return "started"
    finally:
        task.running_task = None
        if task.task_id in tasks and task.status == RetryTaskStatus.PROCESSING:
            task.status = RetryTaskStatus.AWAITING_MANUAL
            task.updated_at = datetime.now(UTC)
