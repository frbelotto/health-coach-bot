from __future__ import annotations

import asyncio
import html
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

from app.config import Settings, get_settings
from app.db import Database
from app.google_health.client import GoogleHealthClient
from app.i18n.invite_guide import InviteGuideService
from app.i18n.service import I18nService
from app.oauth_server import create_oauth_app
from app.telegram.admin import cmd_announce, cmd_invite, cmd_revoke, cmd_users
from app.telegram.callbacks import handle_callback_query
from app.telegram.concurrency import (
    TELEGRAM_CONCURRENT_UPDATES,
    USER_LOCKS_KEY,
    UserLockManager,
)
from app.telegram.handlers import (
    cmd_auth,
    cmd_barcode,
    cmd_cancel,
    cmd_delete_data,
    cmd_disconnect,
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
from app.telegram.llm_setup import cmd_llm
from app.telegram.onboarding import (
    handle_onboarding_callback,
    handle_onboarding_message,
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
    """Log unhandled Telegram update errors without exposing personal update payloads.

    Intent:
        Record unexpected handler exceptions with correlation via ``update_id``
        while suppressing transient network errors and avoiding PII in logs.

    Constraints:
        - Must never log raw ``Update`` representations containing message text
          or Telegram user identity fields.
    """
    err = context.error
    if isinstance(err, (NetworkError, TimedOut)):
        logger.warning("Transient Telegram network error while processing update: %s", err)
        return
    update_id = getattr(update, "update_id", None)
    logger.error(
        "Unhandled exception while processing Telegram update (update_id=%s)",
        update_id,
        exc_info=err,
    )


def build_telegram_application(
    settings: Settings,
    db: Database,
    gh_client: GoogleHealthClient,
    i18n: I18nService,
) -> Application:
    """Build and configure the python-telegram-bot Application with onboarding gate, handlers, and jobs."""
    app = (
        Application.builder()
        .token(settings.telegram_bot_token.get_secret_value())
        .concurrent_updates(TELEGRAM_CONCURRENT_UPDATES)
        .build()
    )
    user_locks = UserLockManager()
    app.bot_data["settings"] = settings
    app.bot_data["db"] = db
    app.bot_data["gh_client"] = gh_client
    app.bot_data["i18n"] = i18n
    app.bot_data["invite_guide"] = InviteGuideService(settings.i18n_locales_dir)
    app.bot_data[USER_LOCKS_KEY] = user_locks
    app.bot_data["retry_queue"] = RetryQueueService(user_locks=user_locks)

    # Group -1: blocking initial onboarding and post-rebuild locale regeneration gate
    app.add_handler(MessageHandler(filters.ALL, handle_onboarding_message), group=-1)
    app.add_handler(CallbackQueryHandler(handle_onboarding_callback), group=-1)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("barcode", cmd_barcode))
    app.add_handler(CommandHandler("auth", cmd_auth))
    app.add_handler(CommandHandler("disconnect", cmd_disconnect))
    app.add_handler(CommandHandler("delete_data", cmd_delete_data))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("summary", cmd_summary))
    app.add_handler(CommandHandler("profile", cmd_profile))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("llm", cmd_llm))
    app.add_handler(CommandHandler("invite", cmd_invite))
    app.add_handler(CommandHandler("users", cmd_users))
    app.add_handler(CommandHandler("revoke", cmd_revoke))
    app.add_handler(CommandHandler("announce", cmd_announce))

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

    encryption_key = settings.token_encryption_key.get_secret_value().strip()
    if not encryption_key:
        raise RuntimeError(
            "TOKEN_ENCRYPTION_KEY is required in .env to encrypt database records at rest."
        )

    i18n = I18nService(settings.i18n_locales_dir)

    try:
        db = Database(settings.database_path, encryption_key)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    await db.init()
    await db.ensure_admin_user(settings.admin_telegram_user_id)

    gh_client = GoogleHealthClient(settings, db, i18n=i18n)
    tg_app = build_telegram_application(settings, db, gh_client, i18n)

    async def _on_oauth_complete(
        telegram_user_id: int,
        status: str,
        redirect_uri: str | None,
    ) -> None:
        user = await db.get_user(telegram_user_id)
        if user is None:
            return
        user_i18n = i18n.for_user(
            user.language_code or "en",
            iana_timezone=user.iana_timezone or "UTC",
        )
        if status == "connected":
            await tg_app.bot.send_message(
                chat_id=telegram_user_id,
                text=user_i18n.msg("auth.connected_notify"),
                parse_mode="HTML",
            )
        elif status == "account_not_linked":
            fallback = "https://health.google.com"
            safe_url = html.escape(redirect_uri or fallback, quote=True)
            await tg_app.bot.send_message(
                chat_id=telegram_user_id,
                text=user_i18n.msg(
                    "auth.account_not_linked_notify",
                    redirect_url=safe_url,
                ),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

    oauth_app = create_oauth_app(
        settings,
        db,
        i18n=i18n,
        gh_client=gh_client,
        on_oauth_complete=_on_oauth_complete,
    )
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

        try:
            await oauth_server.serve()
        finally:
            logger.info("Shutting down Mini Health Coach...")
            await updater.stop()
            await tg_app.stop()
            await gh_client.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
