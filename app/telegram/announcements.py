"""Manual /announce broadcast engine with throttled delivery and anti-spam safeguards."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut

from app.db import Database, UserRecord
from app.i18n.service import normalize_language_code
from app.i18n.translator import translate_announcement_text
from app.telegram.announcement_schedule import (
    _has_valid_timezone,
    classify_announce_recipients,
    is_within_business_hours,
    next_business_window_utc,
)
from app.telegram.messaging import send_with_retry_after

logger = logging.getLogger(__name__)

AnnouncementTranslatorFn = Callable[..., Awaitable[str]]

ANNOUNCEMENT_DISPATCH_INTERVAL_SECONDS = 900
ANNOUNCEMENT_THROTTLE_SECONDS = 0.05
ADMIN_ANNOUNCE_MAX_LENGTH = 3500
ADMIN_ANNOUNCE_DRAFT_TTL_MINUTES = 30
_BROADCAST_LOCK_KEY = "admin_broadcast_lock"


@dataclass(slots=True)
class AdminAnnouncementDraft:
    """Ephemeral in-memory draft awaiting admin broadcast confirmation."""

    draft_id: str
    admin_user_id: int
    raw_text: str
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def is_expired(self) -> bool:
        return datetime.now(UTC) > self.created_at + timedelta(
            minutes=ADMIN_ANNOUNCE_DRAFT_TTL_MINUTES
        )


@dataclass(frozen=True, slots=True)
class BroadcastStats:
    """Aggregate delivery counters for an admin /announce broadcast."""

    total_eligible: int
    sent: int
    queued: int
    skipped_cooldown: int
    blocked: int
    failed: int
    translated_locales: list[str]
    fallback_locales: list[str]


def _get_broadcast_lock(bot_data: dict[str, Any] | None) -> asyncio.Lock:
    if isinstance(bot_data, dict):
        lock = bot_data.get(_BROADCAST_LOCK_KEY)
        if isinstance(lock, asyncio.Lock):
            return lock
        lock = asyncio.Lock()
        bot_data[_BROADCAST_LOCK_KEY] = lock
        return lock
    return asyncio.Lock()


async def _deliver_throttled_batch[BatchItemT](
    items: Sequence[BatchItemT],
    deliver_one: Callable[[BatchItemT], Awaitable[str]],
    *,
    error_context: str,
) -> list[str]:
    """Run delivery coroutines with bounded concurrency (3) and per-message throttle spacing."""
    sem = asyncio.Semaphore(3)
    rate_lock = asyncio.Lock()

    async def _run_item(item: BatchItemT) -> str:
        async with sem:
            async with rate_lock:
                await asyncio.sleep(ANNOUNCEMENT_THROTTLE_SECONDS)
            return await deliver_one(item)

    raw_outcomes = await asyncio.gather(
        *(_run_item(item) for item in items),
        return_exceptions=True,
    )
    outcomes: list[str] = []
    for outcome in raw_outcomes:
        if isinstance(outcome, BaseException):
            logger.error("Unexpected error in %s", error_context, exc_info=outcome)
            outcomes.append("failed")
        else:
            outcomes.append(outcome)
    return outcomes


async def broadcast_admin_announcement(
    bot: Any,
    db: Database,
    *,
    admin_user_id: int,
    raw_text: str,
    bot_data: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
    translator: AnnouncementTranslatorFn | None = None,
) -> BroadcastStats:
    """Translate once per eligible locale, send in business hours, and queue off-hours recipients.

    Intent:
        Deliver an admin ``/announce`` notice safely with 24h anti-spam
        cooldown, concurrency locking, per-locale translation, and Telegram
        rate-limit throttling.

    Constraints:
        - Excludes ``admin_user_id`` from recipients.
        - Enforces 24h cooldown and skips users already in ``pending_announcements``.
        - Never logs announcement body or user PII.
    """
    ref_utc = (now_utc or datetime.now(UTC)).astimezone(UTC)
    lock = _get_broadcast_lock(bot_data)

    async with lock:
        split = await classify_announce_recipients(db, admin_user_id=admin_user_id, now_utc=ref_utc)
        eligible = split.send_now + split.queue_for_business_hours
        if not eligible:
            return BroadcastStats(
                total_eligible=0,
                sent=0,
                queued=0,
                skipped_cooldown=len(split.skipped_cooldown),
                blocked=0,
                failed=0,
                translated_locales=[],
                fallback_locales=[],
            )

        admin_llm = await db.get_user_llm_config(admin_user_id)
        translate_fn = translator or translate_announcement_text

        locale_names: dict[str, str] = {}
        for user in eligible:
            if not user.language_code:
                continue
            try:
                norm = normalize_language_code(user.language_code)
            except ValueError:
                continue
            locale_names.setdefault(norm, user.language_name or norm)

        locale_texts: dict[str, str] = {}
        translated_locales: list[str] = []
        fallback_locales: list[str] = []

        for norm_locale, lang_name in sorted(locale_names.items()):
            if admin_llm is None and translator is None:
                locale_texts[norm_locale] = raw_text
                fallback_locales.append(norm_locale)
                continue
            try:
                translated = await translate_fn(
                    admin_llm,
                    text=raw_text,
                    language_code=norm_locale,
                    language_name=lang_name,
                )
                cleaned = (translated or "").strip()
                if cleaned:
                    locale_texts[norm_locale] = cleaned
                    translated_locales.append(norm_locale)
                else:
                    locale_texts[norm_locale] = raw_text
                    fallback_locales.append(norm_locale)
            except Exception as exc:
                logger.warning(
                    "Admin announcement translation failed for locale=%s (%s); using original text.",
                    norm_locale,
                    exc.__class__.__name__,
                )
                locale_texts[norm_locale] = raw_text
                fallback_locales.append(norm_locale)

        def _text_for(recipient: UserRecord) -> str:
            if not recipient.language_code:
                return raw_text
            try:
                norm = normalize_language_code(recipient.language_code)
            except ValueError:
                return raw_text
            return locale_texts.get(norm, raw_text)

        async def _send_one(recipient: UserRecord) -> str:
            try:
                await send_with_retry_after(
                    bot,
                    chat_id=recipient.telegram_user_id,
                    text=_text_for(recipient),
                )
                await db.mark_user_announced(recipient.telegram_user_id, announced_at=ref_utc)
                return "sent"
            except Forbidden:
                logger.info(
                    "Admin broadcast skipped (bot blocked by user=%s).",
                    recipient.telegram_user_id,
                )
                return "blocked"
            except RetryAfter:
                logger.warning(
                    "Admin broadcast hit extended RetryAfter for user=%s; queueing for retry.",
                    recipient.telegram_user_id,
                )
                await db.enqueue_pending_announcement(
                    telegram_user_id=recipient.telegram_user_id,
                    message_text=_text_for(recipient),
                    deliver_after=ref_utc + timedelta(minutes=5),
                )
                return "queued"
            except TelegramError as exc:
                logger.warning(
                    "Admin broadcast failed for user=%s: %s",
                    recipient.telegram_user_id,
                    exc.__class__.__name__,
                )
                return "failed"

        outcomes = await _deliver_throttled_batch(
            split.send_now,
            _send_one,
            error_context="admin broadcast send task",
        )

        queued_count = sum(1 for o in outcomes if o == "queued")
        for recipient in split.queue_for_business_hours:
            deliver_at = next_business_window_utc(recipient.iana_timezone, now_utc=ref_utc)
            await db.enqueue_pending_announcement(
                telegram_user_id=recipient.telegram_user_id,
                message_text=_text_for(recipient),
                deliver_after=deliver_at,
            )
            queued_count += 1

        return BroadcastStats(
            total_eligible=len(eligible),
            sent=sum(1 for o in outcomes if o == "sent"),
            queued=queued_count,
            skipped_cooldown=len(split.skipped_cooldown),
            blocked=sum(1 for o in outcomes if o == "blocked"),
            failed=sum(1 for o in outcomes if o == "failed"),
            translated_locales=translated_locales,
            fallback_locales=fallback_locales,
        )


async def dispatch_due_pending_announcements(
    bot: Any,
    db: Database,
    *,
    bot_data: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> tuple[int, int, int]:
    """Deliver due queued /announce messages once recipients enter ``09:00–18:00`` local time.

    Intent:
        Flush queued off-hours broadcasts safely under throttling and ``RetryAfter``
        protection without ever sending outside business hours.

    Constraints:
        - Acquires the shared broadcast lock when ``bot_data`` is provided so
          manual ``/announce`` broadcasts and the periodic dispatcher never race.
        - Deletes queued rows on successful delivery or ``Forbidden``.
        - Preserves queued rows on transient ``NetworkError`` / ``TimedOut`` for retry.
    """
    if bot is None or not hasattr(bot, "send_message"):
        return 0, 0, 0

    ref_utc = (now_utc or datetime.now(UTC)).astimezone(UTC)
    lock = _get_broadcast_lock(bot_data)
    async with lock:
        due_rows = await db.list_due_pending_announcements(now_utc=ref_utc)
        if not due_rows:
            return 0, 0, 0

        ready_rows = []
        for rec, user in due_rows:
            if not _has_valid_timezone(user.iana_timezone):
                logger.warning(
                    "Deleting queued announcement id=%s for user=%s with invalid timezone %r.",
                    rec.id,
                    user.telegram_user_id,
                    user.iana_timezone,
                )
                await db.delete_pending_announcement(rec.id)
                continue
            if is_within_business_hours(user.iana_timezone, now_utc=ref_utc):
                ready_rows.append((rec, user))
        if not ready_rows:
            return 0, 0, 0

        async def _deliver_one(entry: tuple[Any, UserRecord]) -> str:
            rec, user = entry
            rec_id = rec.id
            user_id = user.telegram_user_id
            try:
                await send_with_retry_after(bot, chat_id=user_id, text=rec.message_text)
                await db.delete_pending_announcement(rec_id)
                await db.mark_user_announced(user_id, announced_at=ref_utc)
                return "sent"
            except Forbidden:
                logger.info(
                    "Queued announcement skipped (bot blocked by user=%s).",
                    user_id,
                )
                await db.delete_pending_announcement(rec_id)
                return "blocked"
            except BadRequest as exc:
                logger.warning(
                    "Deleting queued announcement id=%s for user=%s due to permanent BadRequest: %s",
                    rec_id,
                    user_id,
                    exc.__class__.__name__,
                )
                await db.delete_pending_announcement(rec_id)
                return "failed"
            except RetryAfter as exc:
                logger.warning(
                    "Extended RetryAfter delivering queued announcement to user=%s (%s); keeping queued.",
                    user_id,
                    exc.__class__.__name__,
                )
                return "failed"
            except (NetworkError, TimedOut, TelegramError) as exc:
                logger.warning(
                    "Transient error delivering queued announcement to user=%s: %s",
                    user_id,
                    exc.__class__.__name__,
                )
                return "failed"

        outcomes = await _deliver_throttled_batch(
            ready_rows,
            _deliver_one,
            error_context="queued announcement dispatch",
        )
        return (
            sum(1 for o in outcomes if o == "sent"),
            sum(1 for o in outcomes if o == "blocked"),
            sum(1 for o in outcomes if o == "failed"),
        )
