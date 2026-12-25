import asyncio
import html
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import Application, ContextTypes

from app.ai.errors import AIErrorAction, classify_ai_error
from app.config import Settings
from app.db import Database, UserRecord
from app.google_health.client import GoogleHealthClient
from app.google_health.oauth import build_authorization_url
from app.i18n.service import I18nService, i18n_for_user
from app.observability import DiagnosticsService, bind_user_context
from app.telegram.alerts import AdminAlertService
from app.telegram.announcements import (
    ANNOUNCEMENT_DISPATCH_INTERVAL_SECONDS,
    dispatch_due_pending_announcements,
)
from app.telegram.deps import get_observability_hub
from app.telegram.features.coach import fetch_and_generate_weekly_summary
from app.telegram.messaging import (
    edit_message_safe,
    parse_retry_after_seconds,
    send_message_safe,
)
from app.telegram.retry import RetryQueueService
from app.telegram.state import IN_FLIGHT_DRAFT_IDS_KEY, purge_expired_ephemeral_states

logger = logging.getLogger(__name__)

WEEKLY_JOB_NAME = "weekly_summary"


async def periodic_cleanup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Purge expired/finalized drafts, stale undo/invite/OAuth/announcement records, and expired retries."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")

    purge_expired_ephemeral_states(context.bot_data)
    diagnostics: DiagnosticsService | None = context.bot_data.get("diagnostics")
    if isinstance(diagnostics, DiagnosticsService):
        diagnostics.prune_expired()

    protected_ids: set[int] = set(context.bot_data.get(IN_FLIGHT_DRAFT_IDS_KEY) or ())
    if retry_queue is not None:
        i18n: I18nService | None = context.bot_data.get("i18n")
        expired_tasks = retry_queue.purge_expired_manual_tasks()
        for expired in expired_tasks:
            try:
                if expired.on_terminal is not None:
                    on_term = expired.on_terminal
                    expired.on_terminal = None
                    await on_term("expired")
                if i18n is not None and expired.status_message_id is not None:
                    exp_user = await db.get_user(expired.telegram_user_id)
                    exp_i18n = i18n_for_user(i18n, exp_user)
                    await edit_message_safe(
                        context.bot,
                        chat_id=expired.chat_id,
                        message_id=expired.status_message_id,
                        text=exp_i18n.msg("ai_retry.already_finished"),
                        reply_markup=None,
                    )
            except Exception as exc:
                logger.warning(
                    "Failed to finalize expired retry task for user %s: %s",
                    expired.telegram_user_id,
                    exc.__class__.__name__,
                )
        protected_ids.update(retry_queue.protected_draft_ids())
    protected_draft_ids: set[int] | None = protected_ids or None

    stats = await db.run_periodic_cleanup(
        protected_draft_ids=protected_draft_ids,
        undo_retention_days=settings.undo_retention_days,
        telemetry_retention_days=settings.telemetry_retention_days,
    )
    if (
        stats.deleted_drafts
        or stats.deleted_logged_entries
        or stats.deleted_invite_tokens
        or stats.deleted_oauth_states
        or stats.deleted_pending_announcements
        or stats.deleted_telemetry_events
    ):
        logger.info(
            "Periodic cleanup purged drafts=%s logged_entries=%s invite_tokens=%s oauth_states=%s pending_announcements=%s telemetry_events=%s",
            stats.deleted_drafts,
            stats.deleted_logged_entries,
            stats.deleted_invite_tokens,
            stats.deleted_oauth_states,
            stats.deleted_pending_announcements,
            stats.deleted_telemetry_events,
        )


async def check_oauth_expiry_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Alert connected users proactively when a Testing-mode OAuth token turns 6 days old."""
    settings: Settings = context.bot_data["settings"]
    if not settings.oauth_testing_expiry_alert:
        return
    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]

    now = datetime.now(UTC)
    for user, tokens in await db.list_connected_oauth_users():
        if tokens.expiry_alert_sent:
            continue
        if now - tokens.refresh_issued_at < timedelta(days=6):
            continue
        with bind_user_context(user.telegram_user_id, hub=get_observability_hub(context.bot_data)):
            user_i18n = i18n_for_user(i18n, user)
            try:
                google_url = await build_authorization_url(
                    settings, db, user.telegram_user_id, ttl_minutes=24 * 60
                )
                await send_message_safe(
                    context.bot,
                    chat_id=user.telegram_user_id,
                    text=user_i18n.msg(
                        "jobs.oauth_expiry_alert",
                        google_url=html.escape(google_url),
                    ),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
            except Forbidden:
                logger.info(
                    "Skipping OAuth expiry alert for blocked user %s; marking alert sent.",
                    user.telegram_user_id,
                )
                await db.mark_oauth_expiry_alert_sent(user.telegram_user_id)
                await asyncio.sleep(0.05)
                continue
            except RetryAfter as exc:
                seconds = parse_retry_after_seconds(exc.retry_after)
                logger.warning(
                    "Rate limited sending OAuth expiry alert to user %s (retry_after=%.1fs)",
                    user.telegram_user_id,
                    seconds,
                )
                await asyncio.sleep(min(max(seconds, 0.1), 30.0))
                continue
            except TelegramError as exc:
                logger.warning(
                    "Failed to send OAuth expiry alert to user %s: %s",
                    user.telegram_user_id,
                    exc.__class__.__name__,
                )
                await asyncio.sleep(0.05)
                continue
            try:
                await db.mark_oauth_expiry_alert_sent(user.telegram_user_id)
            except Exception as exc:
                logger.warning(
                    "Failed to persist OAuth expiry alert flag for user %s: %s",
                    user.telegram_user_id,
                    exc.__class__.__name__,
                )
            await asyncio.sleep(0.05)


async def _dispatch_weekly_summary_for_user(
    *,
    user: UserRecord,
    week_key: str,
    dedup_key: str,
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    gh_client: GoogleHealthClient,
    i18n: I18nService,
    sem: asyncio.Semaphore,
) -> None:
    """Generate and deliver the weekly summary for one user under bounded concurrency."""
    hub = get_observability_hub(context.bot_data)
    async with sem:
        with bind_user_context(user.telegram_user_id, hub=hub):
            llm_config = await db.get_user_llm_config(user.telegram_user_id)
            if llm_config is None:
                return
            tokens = await db.get_oauth_tokens(user.telegram_user_id)
            if tokens is None:
                return

            user_i18n = i18n_for_user(i18n, user)

            async def _mark_done() -> None:
                await db.mark_weekly_summary_sent(user.telegram_user_id, week_key)

            async def _send_error_safe(text: str) -> None:
                try:
                    await send_message_safe(context.bot, chat_id=user.telegram_user_id, text=text)
                except Forbidden:
                    logger.info(
                        "Bot blocked by user=%s while sending weekly summary notice.",
                        user.telegram_user_id,
                    )
                except TelegramError as send_exc:
                    logger.warning(
                        "Failed to send weekly summary notice to user=%s: %s",
                        user.telegram_user_id,
                        send_exc.__class__.__name__,
                    )

            async def _on_terminal(reason: str) -> None:
                logger.info(
                    "Weekly summary retry terminated (%s) for user=%s week=%s; marking week complete.",
                    reason,
                    user.telegram_user_id,
                    week_key,
                )
                await _mark_done()

            async def _run_weekly_summary(is_retry: bool) -> str | None:
                active_user = user
                active_i18n = user_i18n
                active_llm = llm_config
                if is_retry:
                    uid = user.telegram_user_id
                    refreshed_user = await db.get_user(uid)
                    if refreshed_user is None or not refreshed_user.weekly_summary_enabled:
                        await _mark_done()
                        return "weekly_aborted"
                    active_user = refreshed_user
                    active_i18n = i18n_for_user(i18n, active_user)
                    refreshed_llm = await db.get_user_llm_config(uid)
                    refreshed_tokens = await db.get_oauth_tokens(uid)
                    if refreshed_llm is None or refreshed_tokens is None:
                        await _mark_done()
                        return "weekly_aborted"
                    active_llm = refreshed_llm

                summary_text, auth_exc = await fetch_and_generate_weekly_summary(
                    context=context,
                    user=active_user,
                    user_i18n=active_i18n,
                    llm_config=active_llm,
                    gh_client=gh_client,
                )
                if auth_exc is not None:
                    await _send_error_safe(
                        f"🔐 {active_i18n.msg(f'auth_errors.{auth_exc.error_key}')}"
                    )
                    await _mark_done()
                    return "weekly_aborted"
                if summary_text is None:
                    raise RuntimeError(
                        "Weekly summary generation returned no text without auth error."
                    )
                try:
                    sent = await send_message_safe(
                        context.bot,
                        chat_id=active_user.telegram_user_id,
                        text=active_i18n.msg("jobs.weekly_summary_header", summary=summary_text),
                    )
                except Forbidden:
                    logger.info(
                        "Bot blocked by user=%s while delivering weekly summary; marking week complete.",
                        active_user.telegram_user_id,
                    )
                    await _mark_done()
                    return "weekly_aborted"
                if sent is not None:
                    await _mark_done()
                return None

            retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")
            try:
                if retry_queue is not None:
                    await retry_queue.run_with_retry(
                        operation=_run_weekly_summary,
                        bot=context.bot,
                        job_queue=context.job_queue,
                        i18n=user_i18n,
                        telegram_user_id=user.telegram_user_id,
                        chat_id=user.telegram_user_id,
                        task_label="weekly_summary",
                        dedup_key=dedup_key,
                        on_terminal=_on_terminal,
                    )
                else:
                    await _run_weekly_summary(False)
            except Exception as exc:
                logger.exception("Error in weekly summary job for user=%s", user.telegram_user_id)
                await _send_error_safe(user_i18n.msg("jobs.weekly_summary_error"))
                admin_alerts: AdminAlertService | None = context.bot_data.get("admin_alerts")
                if isinstance(admin_alerts, AdminAlertService):
                    await admin_alerts.send_critical_error_alert(
                        source="weekly_summary_job",
                        exc=exc,
                    )
                if retry_queue is None or classify_ai_error(exc).action == AIErrorAction.NONE:
                    await _mark_done()


async def weekly_summary_dispatcher_job(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    now_utc: datetime | None = None,
) -> None:
    """Poll per-user schedules every minute and dispatch due weekly summaries."""
    db: Database = context.bot_data["db"]
    gh_client: GoogleHealthClient = context.bot_data["gh_client"]
    i18n: I18nService = context.bot_data["i18n"]
    retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")

    base_now = now_utc or datetime.now(UTC)
    sem = asyncio.Semaphore(3)
    tasks: list[asyncio.Future[Any] | Any] = []

    for user in await db.list_users():
        if (
            not user.weekly_summary_enabled
            or not user.iana_timezone
            or not user.language_code
            or user.weekly_summary_day_of_week is None
            or user.weekly_summary_hour is None
            or user.weekly_summary_minute is None
        ):
            continue
        try:
            user_tz = ZoneInfo(user.iana_timezone)
        except ZoneInfoNotFoundError, ValueError:
            logger.warning(
                "Skipping weekly summary for user=%s: invalid timezone %r",
                user.telegram_user_id,
                user.iana_timezone,
            )
            continue

        now_local = base_now.astimezone(user_tz)
        target_day = user.weekly_summary_day_of_week
        target_hour = user.weekly_summary_hour
        target_minute = user.weekly_summary_minute

        iso = now_local.isocalendar()
        week_key = f"{iso.year}-W{iso.week:02d}"
        if user.last_weekly_summary_key == week_key:
            continue
        if now_local.weekday() != target_day:
            continue
        if (now_local.hour, now_local.minute) < (target_hour, target_minute):
            continue

        dedup_key = f"weekly_summary:{week_key}"
        if retry_queue is not None and retry_queue.has_active_task(
            user.telegram_user_id, dedup_key
        ):
            continue

        tasks.append(
            _dispatch_weekly_summary_for_user(
                user=user,
                week_key=week_key,
                dedup_key=dedup_key,
                context=context,
                db=db,
                gh_client=gh_client,
                i18n=i18n,
                sem=sem,
            )
        )

    if tasks:
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                logger.error(
                    "Unexpected error in weekly summary dispatcher task",
                    exc_info=result,
                )


async def pending_announcement_dispatcher_job(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    now_utc: datetime | None = None,
) -> None:
    """Deliver queued off-hours /announce messages once recipients enter ``09:00–18:00`` local time.

    Intent:
        Ensure manual admin announcements sent outside a recipient's business
        hours are delivered smoothly when their local window opens.
    """
    db: Database = context.bot_data["db"]
    bot = getattr(context, "bot", None)
    if bot is None:
        return
    await dispatch_due_pending_announcements(
        bot,
        db,
        bot_data=getattr(context, "bot_data", None),
        now_utc=now_utc,
    )


def register_jobs(application: Application, settings: Settings) -> None:
    """Schedule periodic cleanup, multi-user weekly summary dispatcher, and optional OAuth expiry check."""
    job_queue = application.job_queue
    if not job_queue:
        logger.warning("JobQueue unavailable; install python-telegram-bot[job-queue].")
        return

    job_queue.run_repeating(periodic_cleanup_job, interval=300, first=60)
    job_queue.run_repeating(
        weekly_summary_dispatcher_job,
        interval=60,
        first=15,
        name=WEEKLY_JOB_NAME,
    )
    job_queue.run_repeating(
        pending_announcement_dispatcher_job,
        interval=ANNOUNCEMENT_DISPATCH_INTERVAL_SECONDS,
        first=45,
        name="pending_announcements",
    )
    if settings.oauth_testing_expiry_alert:
        job_queue.run_repeating(check_oauth_expiry_job, interval=6 * 3600, first=30)
