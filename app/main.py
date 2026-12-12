from __future__ import annotations

import asyncio
import contextlib
import logging

import uvicorn
from telegram.error import NetworkError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app.ai.factory import validate_configured_models
from app.config import Settings, get_settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.i18n.service import I18nService
from app.oauth_server import create_oauth_app
from app.telegram.admin import cmd_invite, cmd_revoke, cmd_users
from app.telegram.callbacks import handle_callback_query
from app.telegram.handlers import (
    cmd_auth,
    cmd_authcode,
    cmd_barcode,
    cmd_profile,
    cmd_start,
    cmd_summary,
    cmd_today,
    handle_image_document,
    handle_photo,
    handle_text,
    handle_voice_or_audio,
)
from app.telegram.jobs import register_jobs
from app.telegram.onboarding import (
    handle_onboarding_callback,
    handle_onboarding_message,
    run_startup_locale_regeneration,
)
from app.telegram.retry_queue import RetryQueueService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent Telegram Bot API URLs containing TELEGRAM_BOT_TOKEN and noisy periodic jobs from appearing in logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


async def _handle_telegram_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log unhandled Telegram update errors cleanly, keeping transient network blips concise."""
    err = context.error
    if isinstance(err, (NetworkError, TimedOut)):
        logger.warning("Transient Telegram network error while processing update: %s", err)
        return
    logger.error("Unhandled exception while processing Telegram update %r", update, exc_info=err)


def build_telegram_application(
    settings: Settings,
    db: Database,
    gh_client: GoogleHealthClient,
    i18n: I18nService,
) -> Application:
    """Build and configure the python-telegram-bot Application with onboarding gate, handlers, and jobs."""
    app = Application.builder().token(settings.telegram_bot_token.get_secret_value()).build()
    app.bot_data["settings"] = settings
    app.bot_data["db"] = db
    app.bot_data["gh_client"] = gh_client
    app.bot_data["i18n"] = i18n
    app.bot_data["retry_queue"] = RetryQueueService()

    # Group -1: blocking initial onboarding and post-rebuild locale regeneration gate
    app.add_handler(MessageHandler(filters.ALL, handle_onboarding_message), group=-1)
    app.add_handler(CallbackQueryHandler(handle_onboarding_callback), group=-1)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("barcode", cmd_barcode))
    app.add_handler(CommandHandler("auth", cmd_auth))
    app.add_handler(CommandHandler("authcode", cmd_authcode))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("profile", cmd_profile))
    app.add_handler(CommandHandler("invite", cmd_invite))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("revoke", cmd_revoke))

    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.Document.IMAGE, handle_image_document))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice_or_audio))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    app.add_error_handler(_handle_telegram_error)
    register_jobs(app, settings, i18n)
    return app


async def run() -> None:
    """Validate startup configuration and run the Telegram bot alongside the OAuth server."""
    settings = get_settings()
    if not settings.telegram_bot_token.get_secret_value():
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured in .env.")
    if settings.admin_telegram_user_id <= 0:
        raise RuntimeError("ADMIN_TELEGRAM_USER_ID must be set to a positive Telegram user ID.")
    validate_configured_models(settings)
    logger.info(
        "Configured AI tiers — DEFAULT=%s | FAST=%s | COACH=%s | FALLBACKS=%s",
        settings.llm_model,
        settings.llm_fast_model,
        settings.llm_coach_model,
        settings.fallback_model_list,
    )

    encryption_key = settings.token_encryption_key.get_secret_value().strip()
    if not encryption_key:
        raise RuntimeError(
            "TOKEN_ENCRYPTION_KEY is required in .env to encrypt tokens and API keys at rest."
        )

    i18n = I18nService(settings.i18n_config_dir, settings.i18n_locales_dir)
    i18n.load()

    try:
        db = Database(settings.database_path, encryption_key)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    await db.init()
    await db.ensure_admin_user(settings.admin_telegram_user_id)

    gh_client = GoogleHealthClient(settings, db, i18n=i18n)
    oauth_app = create_oauth_app(settings, db, i18n=i18n)
    tg_app = build_telegram_application(settings, db, gh_client, i18n)
    updater = tg_app.updater
    if updater is None:
        raise RuntimeError("Telegram updater is not initialized.")

    uvicorn_config = uvicorn.Config(
        oauth_app,
        host=settings.oauth_host,
        port=settings.oauth_port,
        log_level="info",
        access_log=False,
    )
    oauth_server = uvicorn.Server(uvicorn_config)

    logger.info(
        "Starting Mini Health Coach (OAuth on %s:%s + Telegram Long Polling)...",
        settings.oauth_host,
        settings.oauth_port,
    )

    async with tg_app:
        await tg_app.start()
        await updater.start_polling(drop_pending_updates=True)

        regen_task = asyncio.create_task(run_startup_locale_regeneration(tg_app, settings, i18n))
        try:
            await oauth_server.serve()
        finally:
            logger.info("Shutting down Mini Health Coach...")
            regen_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await regen_task
            await updater.stop()
            await tg_app.stop()
            await gh_client.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
