import asyncio
import contextlib
import html
import logging
import os
import signal
from collections.abc import Iterator
from datetime import UTC, datetime

os.environ.setdefault("PTB_TIMEDELTA", "1")

import aiosqlite
import httpx2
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
from app.i18n.service import I18nService, i18n_for_user
from app.logfire_setup import configure_logfire, instrument_fastapi_app
from app.oauth_server import create_oauth_app
from app.observability import (
    DiagnosticsService,
    ObservabilityHub,
    UserLogBufferHandler,
    register_runtime_secrets,
)
from app.telegram.alerts import AdminAlertService
from app.telegram.callbacks import handle_callback_query
from app.telegram.concurrency import (
    TELEGRAM_CONCURRENT_UPDATES,
    USER_LOCKS_KEY,
    UserLockManager,
)
from app.telegram.features.account import cmd_auth, cmd_delete_data, cmd_disconnect, cmd_start
from app.telegram.features.admin_announce import cmd_announce
from app.telegram.features.admin_stats import cmd_stats
from app.telegram.features.admin_users import cmd_invite, cmd_revoke, cmd_users
from app.telegram.features.barcode import cmd_barcode, handle_image_document
from app.telegram.features.coach import cmd_summary, cmd_today
from app.telegram.features.feedback import cmd_feedback
from app.telegram.features.llm_setup import cmd_llm
from app.telegram.features.onboarding import handle_onboarding_callback
from app.telegram.features.onboarding_gate import handle_onboarding_message
from app.telegram.features.profile import cmd_profile
from app.telegram.handlers import cmd_cancel, handle_photo, handle_text, handle_voice_or_audio
from app.telegram.jobs import register_jobs
from app.telegram.messaging import send_message_safe
from app.telegram.retry import RetryQueueService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent Telegram Bot API URLs containing TELEGRAM_BOT_TOKEN and noisy periodic jobs from appearing in logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("httpcore2").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


class _NoSignalUvicornServer(uvicorn.Server):
    """Uvicorn server subclass that leaves SIGINT/SIGTERM handling to the app loop.

    Intent:
        Prevent Uvicorn's built-in ``capture_signals()`` from restoring ``SIG_DFL``
        and re-raising ``SIGTERM``/``SIGINT`` before ``run()`` finishes tearing down
        Telegram polling, the retry queue, and HTTP clients.
    """

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        """Yield without installing or re-raising OS signal handlers."""
        yield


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
    if err is not None:
        bot_data = getattr(context, "bot_data", None)
        alerts = bot_data.get("admin_alerts") if isinstance(bot_data, dict) else None
        if isinstance(alerts, AdminAlertService):
            await alerts.send_critical_error_alert(
                source="telegram_error_handler",
                exc=err,
                update_id=update_id if isinstance(update_id, int) else None,
            )


def _attach_log_buffer_handler(diagnostics: DiagnosticsService) -> None:
    """Attach a single ``UserLogBufferHandler`` to the root logger idempotently."""
    root = logging.getLogger()
    for existing in list(root.handlers):
        if isinstance(existing, UserLogBufferHandler):
            existing.diagnostics = diagnostics
            return
    root.addHandler(UserLogBufferHandler(diagnostics))


def _make_telemetry_recorder(db: Database):
    """Build a fail-safe runtime recorder catching only expected SQLite errors."""

    async def _record(**kwargs: object) -> None:
        try:
            await db.record_telemetry_event(**kwargs)  # type: ignore[arg-type]
        except aiosqlite.Error as exc:
            logger.warning("Failed to record telemetry event: %s", exc.__class__.__name__)

    return _record


def build_telegram_application(
    settings: Settings,
    db: Database,
    gh_client: GoogleHealthClient,
    i18n: I18nService,
    off_http_client: httpx2.AsyncClient | None = None,
) -> Application:
    """Build and configure the python-telegram-bot Application with onboarding gate, handlers, and jobs."""
    app = (
        Application.builder()
        .token(settings.telegram_bot_token.get_secret_value())
        .concurrent_updates(TELEGRAM_CONCURRENT_UPDATES)
        .build()
    )
    user_locks = UserLockManager()
    diagnostics = DiagnosticsService()
    hub = ObservabilityHub(
        diagnostics=diagnostics,
        telemetry_recorder=_make_telemetry_recorder(db),
    )
    app.bot_data["settings"] = settings
    app.bot_data["db"] = db
    app.bot_data["gh_client"] = gh_client
    if off_http_client is not None:
        app.bot_data["off_http_client"] = off_http_client
    app.bot_data["i18n"] = i18n
    app.bot_data["invite_guide"] = InviteGuideService(settings.i18n_locales_dir)
    app.bot_data[USER_LOCKS_KEY] = user_locks
    app.bot_data["diagnostics"] = diagnostics
    app.bot_data["observability"] = hub
    app.bot_data["admin_alerts"] = AdminAlertService(settings, app.bot)
    app.bot_data["started_at"] = datetime.now(UTC)
    app.bot_data["logfire_enabled"] = False
    app.bot_data["retry_queue"] = RetryQueueService(
        user_locks=user_locks,
        observability_hub=hub,
    )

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
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("feedback", cmd_feedback))

    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.Document.IMAGE, handle_image_document))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice_or_audio))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    app.add_error_handler(_handle_telegram_error)
    register_jobs(app, settings)
    return app


async def run() -> None:
    """Validate startup configuration and run the Telegram bot alongside the OAuth server."""
    settings = get_settings()
    register_runtime_secrets(
        (
            settings.telegram_bot_token.get_secret_value(),
            settings.google_client_secret.get_secret_value(),
            settings.token_encryption_key.get_secret_value(),
            settings.logfire_token.get_secret_value() if settings.logfire_token else None,
        )
    )

    i18n = I18nService(settings.i18n_locales_dir)
    logfire_enabled = configure_logfire(settings)

    try:
        db = Database(settings.database_path, settings.token_encryption_key.get_secret_value())
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    await db.init()
    await db.ensure_admin_user(settings.admin_telegram_user_id)

    gh_client = GoogleHealthClient(settings, db)
    off_http_client = httpx2.AsyncClient(
        timeout=10.0,
        headers={"User-Agent": settings.openfoodfacts_user_agent},
        follow_redirects=True,
        max_redirects=3,
    )
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []
    try:
        tg_app = build_telegram_application(
            settings,
            db,
            gh_client,
            i18n,
            off_http_client=off_http_client,
        )
        tg_bot_data = getattr(tg_app, "bot_data", None)
        if isinstance(tg_bot_data, dict):
            tg_bot_data["logfire_enabled"] = logfire_enabled
            if isinstance(tg_bot_data.get("diagnostics"), DiagnosticsService):
                _attach_log_buffer_handler(tg_bot_data["diagnostics"])

        async def _on_oauth_complete(
            telegram_user_id: int,
            status: str,
            redirect_uri: str | None,
            missing_scopes: list[str] | None = None,
        ) -> None:
            user = await db.get_user(telegram_user_id)
            if user is None:
                return
            user_i18n = i18n_for_user(i18n, user)
            if status == "connected":
                text = user_i18n.msg("auth.connected_notify")
                if missing_scopes:
                    note = user_i18n.msg("auth.partial_scopes_note")
                    if note:
                        text = f"{text}\n\n{note}"
                await send_message_safe(
                    tg_app.bot,
                    chat_id=telegram_user_id,
                    text=text,
                    parse_mode="HTML",
                )
            elif status == "account_not_linked":
                fallback = "https://health.google.com"
                safe_url = html.escape(redirect_uri or fallback, quote=True)
                await send_message_safe(
                    tg_app.bot,
                    chat_id=telegram_user_id,
                    text=user_i18n.msg(
                        "auth.account_not_linked_notify",
                        redirect_url=safe_url,
                    ),
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )

        updater = tg_app.updater
        if updater is None:
            raise RuntimeError("Telegram updater is not initialized.")

        async def _healthcheck() -> bool:
            if not tg_app.running or not updater.running:
                return False
            return await db.check_health()

        oauth_app = create_oauth_app(
            settings,
            db,
            i18n=i18n,
            gh_client=gh_client,
            on_oauth_complete=_on_oauth_complete,
            healthcheck=_healthcheck,
        )
        instrument_fastapi_app(oauth_app, enabled=logfire_enabled)

        uvicorn_config = uvicorn.Config(
            oauth_app,
            host=settings.oauth_host,
            port=settings.oauth_port,
            log_level="info",
            access_log=False,
            timeout_graceful_shutdown=10,
        )
        oauth_server = _NoSignalUvicornServer(uvicorn_config)

        logger.info(
            "Starting Mini Health Coach (OAuth on %s:%s + Telegram Long Polling)...",
            settings.oauth_host,
            settings.oauth_port,
        )

        def _request_shutdown() -> None:
            oauth_server.should_exit = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _request_shutdown)
                installed_signals.append(sig)
            except NotImplementedError:
                continue

        retry_queue: RetryQueueService | None = tg_app.bot_data.get("retry_queue")
        async with tg_app:
            try:
                await tg_app.start()
                await updater.start_polling(
                    drop_pending_updates=True,
                    bootstrap_retries=3,
                )
                admin_alerts = (
                    tg_bot_data.get("admin_alerts") if isinstance(tg_bot_data, dict) else None
                )
                if isinstance(admin_alerts, AdminAlertService):
                    await admin_alerts.send_startup_alert(
                        db_ok=await db.check_health(),
                        logfire_enabled=bool(
                            tg_bot_data.get("logfire_enabled", False)
                            if isinstance(tg_bot_data, dict)
                            else False
                        ),
                        google_preset_migration=db.last_google_preset_migration,
                    )
                await oauth_server.serve()
            finally:
                logger.info("Shutting down Mini Health Coach...")
                if retry_queue is not None and hasattr(retry_queue, "shutdown"):
                    try:
                        await retry_queue.shutdown()
                    except Exception:
                        logger.exception("Error while shutting down RetryQueueService")
                if updater.running:
                    try:
                        await updater.stop()
                    except Exception:
                        logger.exception("Error while stopping Telegram updater")
                if tg_app.running:
                    try:
                        await tg_app.stop()
                    except Exception:
                        logger.exception("Error while stopping Telegram application")
    finally:
        for sig in installed_signals:
            loop.remove_signal_handler(sig)
        try:
            await gh_client.close()
        except Exception:
            logger.exception("Error while closing GoogleHealthClient")
        try:
            await off_http_client.aclose()
        except Exception:
            logger.exception("Error while closing Open Food Facts HTTP client")


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
