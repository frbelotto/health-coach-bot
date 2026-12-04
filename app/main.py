from __future__ import annotations

import asyncio
import logging

import uvicorn
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from app.config import Settings, get_settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.oauth_server import create_oauth_app
from app.telegram.callbacks import handle_callback_query
from app.telegram.handlers import (
    cmd_auth,
    cmd_authcode,
    cmd_language,
    cmd_profile,
    cmd_start,
    cmd_summary,
    cmd_today,
    cmd_water,
    handle_photo,
    handle_text,
    handle_voice_or_audio,
)
from app.telegram.jobs import register_jobs

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent Telegram Bot API URLs containing TELEGRAM_BOT_TOKEN from appearing in logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def build_telegram_application(
    settings: Settings,
    db: Database,
    gh_client: GoogleHealthClient,
) -> Application:
    """Build and configure the python-telegram-bot Application with handlers and jobs."""
    app = Application.builder().token(settings.telegram_bot_token.get_secret_value()).build()
    app.bot_data["settings"] = settings
    app.bot_data["db"] = db
    app.bot_data["gh_client"] = gh_client

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("auth", cmd_auth))
    app.add_handler(CommandHandler("authcode", cmd_authcode))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("water", cmd_water))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("profile", cmd_profile))
    app.add_handler(CommandHandler("language", cmd_language))

    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice_or_audio))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    register_jobs(app, settings)
    return app


async def run() -> None:
    """Validate startup configuration and run the Telegram bot alongside the OAuth server."""
    settings = get_settings()
    if not settings.telegram_bot_token.get_secret_value():
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured in .env.")
    if settings.allowed_telegram_user_id <= 0:
        raise RuntimeError("ALLOWED_TELEGRAM_USER_ID must be set to a positive Telegram user ID.")

    encryption_key = settings.token_encryption_key.get_secret_value()
    if not encryption_key:
        logger.warning("TOKEN_ENCRYPTION_KEY is not set; OAuth refresh tokens will be stored unencrypted in SQLite.")

    db = Database(settings.database_path, encryption_key)
    await db.init()

    gh_client = GoogleHealthClient(settings, db)
    oauth_app = create_oauth_app(settings, db)
    tg_app = build_telegram_application(settings, db, gh_client)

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
        assert tg_app.updater is not None
        await tg_app.updater.start_polling(drop_pending_updates=True)

        try:
            await oauth_server.serve()
        finally:
            logger.info("Shutting down Mini Health Coach...")
            await tg_app.updater.stop()
            await tg_app.stop()
            await gh_client.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
