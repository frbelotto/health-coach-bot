"""Manual /announce broadcast engine with business-hours queueing and anti-spam safeguards."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut

from app.db import Database, UserRecord
from app.i18n.service import normalize_language_code
from app.i18n.translator import translate_announcement_text
from app.telegram.retry_queue import send_message_safe

logger = logging.getLogger(__name__)

AnnouncementTranslatorFn = Callable[..., Awaitable[str]]

BUSINESS_HOURS_START = 9
BUSINESS_HOURS_END = 18
ANNOUNCEMENT_COOLDOWN_HOURS = 24
ANNOUNCEMENT_DISPATCH_INTERVAL_SECONDS = 900
ANNOUNCEMENT_THROTTLE_SECONDS = 0.05
ADMIN_ANNOUNCE_MAX_LENGTH = 3500
ADMIN_ANNOUNCE_STATES_KEY = "admin_announce_states"
ADMIN_ANNOUNCE_DRAFTS_KEY = "admin_announce_drafts"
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
class RecipientSplit:
    """Classification of onboarded recipients under business-hours and 24h anti-spam rules."""

    send_now: list[UserRecord]
    queue_for_business_hours: list[UserRecord]
    skipped_cooldown: list[UserRecord]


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


@dataclass(frozen=True, slots=True)
class AnnounceQueueStatus:
    """Snapshot of pending queued announcements and recipient eligibility."""

    total_other_onboarded: int
    in_business_hours_now: int
    off_hours_eligible: int
    in_cooldown_or_queued: int
    queued_pending_count: int


def is_within_business_hours(
    iana_timezone: str | None,
    *,
    now_utc: datetime | None = None,
) -> bool:
    """Return True when the user's local hour is within ``09:00–18:00``.

    Intent:
        Avoid disturbing users with manual broadcasts outside local business hours.

    Constraints:
        - Returns ``False`` when ``iana_timezone`` is missing or invalid.
    """
    if not iana_timezone:
        return False
    try:
        tz = ZoneInfo(iana_timezone)
    except ZoneInfoNotFoundError:
        return False
    ref_utc = now_utc or datetime.now(UTC)
    local_now = ref_utc.astimezone(tz)
    return BUSINESS_HOURS_START <= local_now.hour < BUSINESS_HOURS_END


def next_business_window_utc(
    iana_timezone: str | None,
    *,
    now_utc: datetime | None = None,
) -> datetime:
    """Compute the next ``09:00`` local business-hours opening converted to UTC.

    Intent:
        Schedule off-hours ``/announce`` messages for ``09:00`` in each
        recipient's own ``ZoneInfo``.
    """
    ref_utc = (now_utc or datetime.now(UTC)).astimezone(UTC)
    if not iana_timezone:
        return ref_utc
    try:
        tz = ZoneInfo(iana_timezone)
    except ZoneInfoNotFoundError:
        return ref_utc

    local_now = ref_utc.astimezone(tz)
    if BUSINESS_HOURS_START <= local_now.hour < BUSINESS_HOURS_END:
        return ref_utc
    target_date = (
        local_now.date()
        if local_now.hour < BUSINESS_HOURS_START
        else local_now.date() + timedelta(days=1)
    )
    local_open = datetime.combine(target_date, time(BUSINESS_HOURS_START, 0), tzinfo=tz)
    return local_open.astimezone(UTC)


def _has_valid_timezone(iana_timezone: str | None) -> bool:
    """Return True when ``iana_timezone`` resolves to a valid ZoneInfo."""
    if not iana_timezone:
        return False
    try:
        ZoneInfo(iana_timezone)
        return True
    except ZoneInfoNotFoundError:
        return False


async def classify_announce_recipients(
    db: Database,
    *,
    admin_user_id: int,
    now_utc: datetime | None = None,
) -> RecipientSplit:
    """Partition other onboarded users into immediate send, business-hours queue, or cooldown skip.

    Intent:
        Enforce a 24-hour per-user anti-spam cooldown (including already-queued
        recipients) and separate immediate business-hours delivery from off-hours
        queueing.
    """
    ref_utc = (now_utc or datetime.now(UTC)).astimezone(UTC)
    cutoff = ref_utc - timedelta(hours=ANNOUNCEMENT_COOLDOWN_HOURS)
    others = await db.list_onboarded_users(exclude_user_id=admin_user_id)
    pending_uids = await db.list_pending_announcement_user_ids()

    send_now: list[UserRecord] = []
    queue_for_business_hours: list[UserRecord] = []
    skipped_cooldown: list[UserRecord] = []

    for user in others:
        if user.telegram_user_id in pending_uids or (
            user.last_announced_at is not None and user.last_announced_at > cutoff
        ):
            skipped_cooldown.append(user)
        elif not _has_valid_timezone(user.iana_timezone):
            logger.warning(
                "Skipping announcement recipient user=%s with invalid timezone %r.",
                user.telegram_user_id,
                user.iana_timezone,
            )
            continue
        elif is_within_business_hours(user.iana_timezone, now_utc=ref_utc):
            send_now.append(user)
        else:
            queue_for_business_hours.append(user)

    return RecipientSplit(
        send_now=send_now,
        queue_for_business_hours=queue_for_business_hours,
        skipped_cooldown=skipped_cooldown,
    )


async def _send_with_retry_after(
    bot: Any,
    *,
    chat_id: int,
    text: str,
) -> Any:
    """Send a Telegram message, respecting ``RetryAfter`` backoff once when ``<= 30s``."""
    try:
        return await send_message_safe(bot, chat_id=chat_id, text=text)
    except RetryAfter as exc:
        raw_delay = exc.retry_after
        seconds = (
            raw_delay.total_seconds() if isinstance(raw_delay, timedelta) else float(raw_delay)
        )
        if seconds > 30.0:
            raise
        await asyncio.sleep(max(seconds, 0.1))
        return await send_message_safe(bot, chat_id=chat_id, text=text)


def _get_broadcast_lock(bot_data: dict[str, Any] | None) -> asyncio.Lock:
    if isinstance(bot_data, dict):
        lock = bot_data.get(_BROADCAST_LOCK_KEY)
        if isinstance(lock, asyncio.Lock):
            return lock
        lock = asyncio.Lock()
        bot_data[_BROADCAST_LOCK_KEY] = lock
        return lock
    return asyncio.Lock()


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

        sem = asyncio.Semaphore(3)
        rate_lock = asyncio.Lock()

        async def _send_one(recipient: UserRecord) -> str:
            async with sem:
                async with rate_lock:
                    await asyncio.sleep(ANNOUNCEMENT_THROTTLE_SECONDS)
                try:
                    await _send_with_retry_after(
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

        raw_outcomes = await asyncio.gather(
            *(_send_one(u) for u in split.send_now), return_exceptions=True
        )
        outcomes: list[str] = []
        for outcome in raw_outcomes:
            if isinstance(outcome, BaseException):
                logger.error("Unexpected error in admin broadcast send task", exc_info=outcome)
                outcomes.append("failed")
            else:
                outcomes.append(outcome)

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

        sem = asyncio.Semaphore(3)
        rate_lock = asyncio.Lock()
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

        async def _deliver_one(rec_id: int, user_id: int, text: str) -> str:
            async with sem:
                async with rate_lock:
                    await asyncio.sleep(ANNOUNCEMENT_THROTTLE_SECONDS)
                try:
                    await _send_with_retry_after(bot, chat_id=user_id, text=text)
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

        raw_outcomes = await asyncio.gather(
            *(
                _deliver_one(rec.id, user.telegram_user_id, rec.message_text)
                for rec, user in ready_rows
            ),
            return_exceptions=True,
        )
        outcomes: list[str] = []
        for outcome in raw_outcomes:
            if isinstance(outcome, BaseException):
                logger.error("Unexpected error in queued announcement dispatch", exc_info=outcome)
                outcomes.append("failed")
            else:
                outcomes.append(outcome)
        return (
            sum(1 for o in outcomes if o == "sent"),
            sum(1 for o in outcomes if o == "blocked"),
            sum(1 for o in outcomes if o == "failed"),
        )


async def get_announce_queue_status(
    db: Database,
    *,
    admin_user_id: int,
    now_utc: datetime | None = None,
) -> AnnounceQueueStatus:
    """Return current business-hours eligibility and queued /announce counts."""
    split = await classify_announce_recipients(db, admin_user_id=admin_user_id, now_utc=now_utc)
    queued_count = await db.count_pending_announcements()
    total_others = (
        len(split.send_now) + len(split.queue_for_business_hours) + len(split.skipped_cooldown)
    )
    return AnnounceQueueStatus(
        total_other_onboarded=total_others,
        in_business_hours_now=len(split.send_now),
        off_hours_eligible=len(split.queue_for_business_hours),
        in_cooldown_or_queued=len(split.skipped_cooldown),
        queued_pending_count=queued_count,
    )
