"""Retry status card formatting, inline keyboards, and Telegram delivery helpers."""

from __future__ import annotations

import logging
from typing import Any, Literal

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Forbidden, TelegramError

from app.ai.errors import AIErrorAction, AIErrorClassification, format_delay_label
from app.i18n.service import I18nLike
from app.telegram.messaging import edit_message_safe, send_message_safe
from app.telegram.retry.models import RetryTask, RetryTaskStatus

logger = logging.getLogger(__name__)

NotifyResult = Literal["sent", "forbidden", "failed"]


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


def format_initial_retry_alert(
    classification: AIErrorClassification,
    *,
    initial_status: RetryTaskStatus,
    retry_delays: tuple[int, ...],
    i18n: I18nLike,
) -> str:
    """Format the initial retry alert message based on queue status and error class."""
    reason_text = i18n.msg(f"ai_retry.reason.{classification.kind}")
    if initial_status == RetryTaskStatus.PENDING:
        return i18n.msg(
            "ai_retry.scheduled",
            reason=reason_text,
            first_delay=format_delay_label(retry_delays[0]),
            max_attempts=len(retry_delays),
        )
    if classification.action == AIErrorAction.MANUAL_RETRY:
        return i18n.msg("ai_retry.quota_exceeded", reason=reason_text)
    return i18n.msg("ai_retry.exhausted_manual", max_attempts=len(retry_delays))


def format_retry_progress_text(
    task: RetryTask,
    *,
    max_attempts: int,
    manual_trigger: bool,
    i18n: I18nLike,
) -> str:
    """Format the transient status text shown while a queued retry is executing."""
    if manual_trigger:
        return i18n.msg("ai_retry.retrying_now")
    return i18n.msg(
        "ai_retry.retrying_attempt",
        attempt=task.attempt_count + 1,
        max_attempts=max_attempts,
    )


def format_retry_outcome_text(outcome: str | None, *, i18n: I18nLike) -> str:
    """Format the terminal status text after a retry operation returns without raising."""
    if outcome == "draft_inactive":
        return i18n.msg("ai_retry.draft_no_longer_active")
    if outcome == "weekly_aborted":
        return i18n.msg("ai_retry.already_finished")
    return i18n.msg("ai_retry.resolved")


def format_rescheduled_alert(
    classification: AIErrorClassification,
    *,
    scheduled: bool,
    manual_trigger: bool,
    attempt_count: int,
    max_attempts: int,
    delay_seconds: int,
    i18n: I18nLike,
) -> str:
    """Format status text after a transient retry failure is rescheduled or paused."""
    if not scheduled:
        return i18n.msg("ai_retry.exhausted_manual", max_attempts=max_attempts)
    reason = i18n.msg(f"ai_retry.reason.{classification.kind}")
    delay_label = format_delay_label(delay_seconds)
    if manual_trigger:
        return i18n.msg(
            "ai_retry.scheduled",
            reason=reason,
            first_delay=delay_label,
            max_attempts=max_attempts,
        )
    return i18n.msg(
        "ai_retry.retry_failed_rescheduled",
        attempt=attempt_count,
        max_attempts=max_attempts,
        reason=reason,
        next_delay=delay_label,
    )


async def notify_retry_status(
    task: RetryTask,
    *,
    bot: Any,
    i18n: I18nLike,
    text: str,
    parse_mode: str | None = "HTML",
    with_keyboard: bool = False,
) -> NotifyResult:
    """Update a task's status bubble in place or send a reply, classifying Forbidden errors."""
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
            return "sent"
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
        return "forbidden"
    except TelegramError as exc:
        logger.warning(
            "[retry:%s] Failed to deliver retry status message: %s",
            task.task_id,
            exc,
        )
        return "failed"
    if sent and getattr(sent, "message_id", None) is not None:
        task.status_message_id = sent.message_id
    return "sent"
