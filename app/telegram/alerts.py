"""Proactive, rate-limited, secret-redacted Telegram alerts for the bot administrator."""

import html
import logging
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from telegram.error import NetworkError, TelegramError, TimedOut

from app import __version__
from app.ai.errors import AIErrorAction, classify_ai_error
from app.config import Settings
from app.db.migrations import GooglePresetMigrationResult
from app.observability import redact_excerpt
from app.telegram.messaging import send_message_safe

logger = logging.getLogger(__name__)

_BURST_WINDOW_SECONDS = 600.0
_MAX_ALERTS_PER_BURST_WINDOW = 5


class AdminAlertService:
    """Rate-limited Telegram notifications for startup/restart and critical runtime errors.

    Intent:
        Alert the administrator promptly on unexpected restarts and unhandled
        exceptions without spamming on transient network blips or queued AI retries.

    Constraints:
        - Never include secrets, tokens, raw Telegram updates, or user PII.
        - Suppresses ``NetworkError``, ``TimedOut``, and transient AI failures
          handled by ``RetryQueueService``.
        - Enforces per-signature cooldown and a global burst cap.
    """

    def __init__(
        self,
        settings: Settings,
        bot: Any,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._bot = bot
        self._clock = clock
        self._last_sent_by_signature: dict[str, float] = {}
        self._recent_error_times: deque[float] = deque()
        self._suppressed_count = 0

    @property
    def enabled(self) -> bool:
        """Return whether proactive admin alerts are enabled."""
        return self._settings.admin_alerts_enabled and self._settings.admin_telegram_user_id > 0

    def _prune_state(self, now: float) -> None:
        burst_cutoff = now - _BURST_WINDOW_SECONDS
        while self._recent_error_times and self._recent_error_times[0] < burst_cutoff:
            self._recent_error_times.popleft()
        sig_cutoff = now - max(self._settings.admin_alert_cooldown_seconds, 1) * 2
        stale = [sig for sig, ts in self._last_sent_by_signature.items() if ts < sig_cutoff]
        for sig in stale:
            self._last_sent_by_signature.pop(sig, None)

    async def send_startup_alert(
        self,
        *,
        db_ok: bool,
        logfire_enabled: bool,
        google_preset_migration: GooglePresetMigrationResult | None = None,
    ) -> bool:
        """Send a concise startup/restart notification to ``ADMIN_TELEGRAM_USER_ID``."""
        if not self.enabled or self._bot is None:
            return False
        db_label = "OK" if db_ok else "ERROR"
        logfire_label = "ON" if logfire_enabled else "OFF"
        migration_line = ""
        if google_preset_migration is not None and google_preset_migration.migrated > 0:
            migration_line = (
                "\n🔄 Google LLM preset → <code>gemini-helium</code>: "
                f"<code>{google_preset_migration.migrated} migrated</code>, "
                f"<code>{google_preset_migration.custom_kept} custom kept</code>"
            )
        text = (
            f"🚀 <b>Mini Health Coach v{html.escape(__version__)} started</b>\n"
            f"DB: <code>{db_label}</code> • Logfire: <code>{logfire_label}</code>"
            f"{migration_line}"
        )
        try:
            await send_message_safe(
                self._bot,
                chat_id=self._settings.admin_telegram_user_id,
                text=text,
                parse_mode="HTML",
            )
            return True
        except TelegramError as exc:
            logger.warning("Failed to send startup alert to admin: %s", exc.__class__.__name__)
            return False

    async def send_critical_error_alert(
        self,
        *,
        source: str,
        exc: BaseException,
        update_id: int | None = None,
    ) -> bool:
        """Send a deduplicated, redacted critical error alert if not filtered or rate-limited."""
        if not self.enabled or self._bot is None:
            return False
        if isinstance(exc, (NetworkError, TimedOut)):
            return False
        if classify_ai_error(exc).action != AIErrorAction.NONE:
            return False

        now = self._clock()
        self._prune_state(now)
        signature = f"{source}:{exc.__class__.__name__}"
        last_sent = self._last_sent_by_signature.get(signature)
        if (
            last_sent is not None
            and (now - last_sent) < self._settings.admin_alert_cooldown_seconds
        ):
            self._suppressed_count += 1
            return False
        if len(self._recent_error_times) >= _MAX_ALERTS_PER_BURST_WINDOW:
            self._suppressed_count += 1
            return False

        safe_summary = redact_excerpt(str(exc), max_chars=240) or exc.__class__.__name__
        update_line = (
            f"\n<b>Update ID:</b> <code>{update_id}</code>" if update_id is not None else ""
        )
        suppressed_note = (
            f"\n<i>({self._suppressed_count} similar/burst alert(s) suppressed)</i>"
            if self._suppressed_count > 0
            else ""
        )
        text = (
            "🚨 <b>Critical Bot Error</b>\n"
            f"<b>Source:</b> <code>{html.escape(source)}</code>\n"
            f"<b>Type:</b> <code>{html.escape(exc.__class__.__name__)}</code>"
            f"{update_line}\n"
            f"<b>Detail:</b> <code>{html.escape(safe_summary)}</code>"
            f"{suppressed_note}"
        )
        try:
            await send_message_safe(
                self._bot,
                chat_id=self._settings.admin_telegram_user_id,
                text=text,
                parse_mode="HTML",
            )
        except TelegramError as send_exc:
            logger.warning(
                "Failed to deliver critical error alert to admin: %s",
                send_exc.__class__.__name__,
            )
            return False

        self._last_sent_by_signature[signature] = now
        self._recent_error_times.append(now)
        self._suppressed_count = 0
        return True
