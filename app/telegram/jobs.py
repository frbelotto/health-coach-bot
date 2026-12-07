from __future__ import annotations

import html
import logging
from datetime import UTC, datetime, time, timedelta

from telegram.ext import ContextTypes

from app.ai.coach import CoachDeps, generate_weekly_summary_text
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAPIError, GoogleHealthAuthError, GoogleHealthClient
from app.google_health.queries import get_health_range_summary
from app.i18n.service import I18nService
from app.oauth_server import build_authorization_url
from app.telegram.callbacks import _cleanup_media_files
from app.telegram.retry_queue import RetryQueueService, edit_message_safe, send_message_safe

logger = logging.getLogger(__name__)

WEEKLY_JOB_NAME = "weekly_summary"


async def cleanup_stale_media_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove temporary media files from expired or finalized drafts and purge expired manual retries."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")

    protected_draft_ids: set[int] | None = None
    if retry_queue is not None:
        i18n: I18nService | None = context.bot_data.get("i18n")
        expired_tasks = retry_queue.purge_expired_manual_tasks()
        if i18n is not None:
            for expired in expired_tasks:
                if expired.status_message_id is not None:
                    await edit_message_safe(
                        context.bot,
                        chat_id=expired.chat_id,
                        message_id=expired.status_message_id,
                        text=i18n.msg("ai_retry.already_finished"),
                        reply_markup=None,
                    )
        protected_draft_ids = retry_queue.protected_draft_ids() or None

    stale_paths = await db.expire_and_collect_stale_media(protected_draft_ids=protected_draft_ids)
    if stale_paths:
        _cleanup_media_files(stale_paths, settings.media_cache_dir)


async def check_oauth_expiry_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Proactively alert on day 6 before the 7-day OAuth Testing token expires."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]

    if settings.allowed_telegram_user_id <= 0:
        return

    tokens = await db.get_oauth_tokens()
    if not tokens or tokens.expiry_alert_sent:
        return

    age = datetime.now(UTC) - tokens.refresh_issued_at
    if age >= timedelta(days=6):
        base = settings.public_base_url.rstrip("/")
        tailscale_link = f"{base}/oauth/start"
        google_url = await build_authorization_url(settings, db)
        await context.bot.send_message(
            chat_id=settings.allowed_telegram_user_id,
            text=i18n.msg(
                "jobs.oauth_expiry_alert",
                tailscale_url=html.escape(tailscale_link),
                google_url=html.escape(google_url),
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await db.mark_oauth_expiry_alert_sent()


async def weekly_summary_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send the automatic weekly summary on the configured day, time, and onboarding timezone."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    gh_client: GoogleHealthClient = context.bot_data["gh_client"]
    i18n: I18nService = context.bot_data["i18n"]

    if settings.allowed_telegram_user_id <= 0:
        return

    end_d = datetime.now(i18n.tz).date()
    start_d = end_d - timedelta(days=6)
    try:
        weekly_summary = await get_health_range_summary(
            gh_client,
            start_date=start_d,
            end_date=end_d,
            tz=i18n.tz,
            include_meal_details=False,
            include_body_lookback=True,
        )
    except GoogleHealthAuthError as exc:
        await send_message_safe(
            context.bot,
            chat_id=settings.allowed_telegram_user_id,
            text=f"🔐 {i18n.msg(f'auth_errors.{exc.error_key}')}",
        )
        return
    except (GoogleHealthAPIError, Exception):
        logger.exception("Error fetching weekly summary Google Health data")
        await context.bot.send_message(
            chat_id=settings.allowed_telegram_user_id,
            text=i18n.msg("jobs.weekly_summary_error"),
        )
        return

    deps = CoachDeps(
        settings=settings,
        db=db,
        gh_client=gh_client,
        telegram_user_id=settings.allowed_telegram_user_id,
        language=i18n.language_code,
        tz=i18n.tz,
    )

    async def _run_weekly_summary(is_retry: bool) -> None:
        fresh_summary = weekly_summary
        if is_retry:
            try:
                fresh_summary = await get_health_range_summary(
                    gh_client,
                    start_date=start_d,
                    end_date=end_d,
                    tz=i18n.tz,
                    include_meal_details=False,
                    include_body_lookback=True,
                )
            except GoogleHealthAuthError as exc:
                await send_message_safe(
                    context.bot,
                    chat_id=settings.allowed_telegram_user_id,
                    text=f"🔐 {i18n.msg(f'auth_errors.{exc.error_key}')}",
                )
                return
        summary_text = await generate_weekly_summary_text(deps, preloaded_summary=fresh_summary)
        await send_message_safe(
            context.bot,
            chat_id=settings.allowed_telegram_user_id,
            text=i18n.msg("jobs.weekly_summary_header", summary=summary_text),
        )

    retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")
    try:
        if retry_queue is not None:
            await retry_queue.run_with_retry(
                operation=_run_weekly_summary,
                bot=context.bot,
                job_queue=context.job_queue,
                i18n=i18n,
                telegram_user_id=settings.allowed_telegram_user_id,
                chat_id=settings.allowed_telegram_user_id,
                task_label="weekly_summary",
                dedup_key="weekly_summary",
            )
        else:
            await _run_weekly_summary(False)
    except Exception:
        logger.exception("Error in weekly summary job")
        await context.bot.send_message(
            chat_id=settings.allowed_telegram_user_id,
            text=i18n.msg("jobs.weekly_summary_error"),
        )


def schedule_weekly_summary_job(application, settings: Settings, i18n: I18nService) -> None:
    """Schedule (or reschedule) the weekly summary job using the onboarding-selected timezone."""
    job_queue = application.job_queue
    if not job_queue:
        logger.warning("JobQueue unavailable; install python-telegram-bot[job-queue].")
        return

    for existing in job_queue.get_jobs_by_name(WEEKLY_JOB_NAME):
        existing.schedule_removal()

    # python-telegram-bot uses 0=Sunday..6=Saturday; .env uses Python convention 0=Monday..6=Sunday
    ptb_day = (settings.weekly_summary_day_of_week + 1) % 7
    target_time = time(
        hour=settings.weekly_summary_hour,
        minute=settings.weekly_summary_minute,
        tzinfo=i18n.tz,
    )
    job_queue.run_daily(
        weekly_summary_job,
        time=target_time,
        days=(ptb_day,),
        name=WEEKLY_JOB_NAME,
    )


def register_jobs(application, settings: Settings, i18n: I18nService) -> None:
    """Schedule media cleanup, daily OAuth expiry check, and (when configured) weekly summary."""
    job_queue = application.job_queue
    if not job_queue:
        logger.warning("JobQueue unavailable; install python-telegram-bot[job-queue].")
        return

    job_queue.run_repeating(cleanup_stale_media_job, interval=300, first=60)
    job_queue.run_repeating(check_oauth_expiry_job, interval=6 * 3600, first=30)

    if i18n.is_configured:
        schedule_weekly_summary_job(application, settings, i18n)
