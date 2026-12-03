from __future__ import annotations

import html
import logging
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from telegram.ext import ContextTypes

from app.ai.coach import CoachDeps, generate_weekly_summary_text
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.oauth_server import build_authorization_url

logger = logging.getLogger(__name__)


async def cleanup_stale_media_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove mídias temporárias de rascunhos expirados ou finalizados."""
    db: Database = context.bot_data["db"]
    stale_paths = await db.expire_and_collect_stale_media()
    for raw in stale_paths:
        try:
            Path(raw).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Erro ao remover mídia expirada %s: %s", raw, exc)


async def check_oauth_expiry_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Alerta proativamente no 6º dia antes da expiração de 7 dias do token OAuth em modo Testing."""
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
                "⏰ <b>Renovação preventiva do Google Health</b>\n\n"
                "Seu login OAuth em modo <i>Testing</i> completa 6 dias hoje e expira amanhã.\n"
                "Toque em um dos links abaixo para renovar em 1 clique:\n\n"
                f"• <a href=\"{html.escape(tailscale_link)}\">Renovar via Tailscale</a>\n"
                f"• <a href=\"{html.escape(google_url)}\">Renovar direto no Google</a>"
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await db.mark_oauth_expiry_alert_sent()


async def weekly_summary_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Envia o resumo semanal automático no dia e horário configurados no .env."""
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
    except Exception as exc:
        logger.exception("Erro no job de resumo semanal")
        await context.bot.send_message(
            chat_id=settings.allowed_telegram_user_id,
            text=f"⚠️ Não foi possível gerar o resumo semanal automático: {exc}",
        )
        return

    await context.bot.send_message(
        chat_id=settings.allowed_telegram_user_id,
        text=f"📊 Resumo Semanal do Coach\n\n{summary_text}",
    )


def register_jobs(application, settings: Settings) -> None:
    """Agenda limpeza de mídia, checagem diária de expiração OAuth e resumo semanal."""
    job_queue = application.job_queue
    if not job_queue:
        logger.warning("JobQueue indisponível; instale python-telegram-bot[job-queue].")
        return

    job_queue.run_repeating(cleanup_stale_media_job, interval=300, first=60)
    job_queue.run_repeating(check_oauth_expiry_job, interval=6 * 3600, first=30)

    # python-telegram-bot usa 0=domingo..6=sábado; nosso .env usa padrão Python 0=segunda..6=domingo
    ptb_day = (settings.weekly_summary_day_of_week + 1) % 7
    target_time = time(
        hour=settings.weekly_summary_hour,
        minute=settings.weekly_summary_minute,
        tzinfo=settings.tz,
    )
    job_queue.run_daily(weekly_summary_job, time=target_time, days=(ptb_day,))
