from __future__ import annotations

import html
import logging
from datetime import UTC, datetime, time, timedelta

from telegram.ext import ContextTypes

from app.ai.coach import CoachDeps, generate_weekly_summary_text
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.oauth_server import build_authorization_url
from app.telegram.callbacks import _cleanup_media_files

logger = logging.getLogger(__name__)


async def cleanup_stale_media_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove temporary media files from expired or finalized drafts."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    stale_paths = await db.expire_and_collect_stale_media()
    if stale_paths:
        _cleanup_media_files(stale_paths, settings.media_cache_dir)


async def check_oauth_expiry_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Proactively alert on day 6 before the 7-day OAuth Testing token expires."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]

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
            text=(
                "⏰ <b>Proactive Google Health Renewal</b>\n\n"
                "Your OAuth login in <i>Testing</i> mode turns 6 days old today and expires tomorrow.\n"
                "Tap one of the links below to renew in 1 click:\n\n"
                f"• <a href=\"{html.escape(tailscale_link)}\">Renew via Tailscale</a>\n"
                f"• <a href=\"{html.escape(google_url)}\">Renew directly with Google</a>"
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await db.mark_oauth_expiry_alert_sent()


async def weekly_summary_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send the automatic weekly summary on the day and time configured in .env."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    gh_client: GoogleHealthClient = context.bot_data["gh_client"]

    if settings.allowed_telegram_user_id <= 0:
        return

    deps = CoachDeps(
        settings=settings,
        db=db,
        gh_client=gh_client,
        telegram_user_id=settings.allowed_telegram_user_id,
    )
    try:
        summary_text = await generate_weekly_summary_text(deps)
    except Exception:
        logger.exception("Error in weekly summary job")
        await context.bot.send_message(
            chat_id=settings.allowed_telegram_user_id,
            text="⚠️ Could not generate the automatic weekly summary right now.",
        )
        return

    await context.bot.send_message(
        chat_id=settings.allowed_telegram_user_id,
        text=f"📊 Weekly Coach Summary\n\n{summary_text}",
    )


def register_jobs(application, settings: Settings) -> None:
    """Schedule media cleanup, daily OAuth expiry check, and weekly summary jobs."""
    job_queue = application.job_queue
    if not job_queue:
        logger.warning("JobQueue unavailable; install python-telegram-bot[job-queue].")
        return

    job_queue.run_repeating(cleanup_stale_media_job, interval=300, first=60)
    job_queue.run_repeating(check_oauth_expiry_job, interval=6 * 3600, first=30)

    # python-telegram-bot uses 0=Sunday..6=Saturday; .env uses Python convention 0=Monday..6=Sunday
    ptb_day = (settings.weekly_summary_day_of_week + 1) % 7
    target_time = time(
        hour=settings.weekly_summary_hour,
        minute=settings.weekly_summary_minute,
        tzinfo=settings.tz,
    )
    job_queue.run_daily(weekly_summary_job, time=target_time, days=(ptb_day,))
