"""Business-hours scheduling, timezone checks, and recipient classification for /announce."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.db import Database, UserRecord

logger = logging.getLogger(__name__)

BUSINESS_HOURS_START = 9
BUSINESS_HOURS_END = 18
ANNOUNCEMENT_COOLDOWN_HOURS = 24


@dataclass(frozen=True, slots=True)
class RecipientSplit:
    """Classification of onboarded recipients under business-hours and 24h anti-spam rules."""

    send_now: list[UserRecord]
    queue_for_business_hours: list[UserRecord]
    skipped_cooldown: list[UserRecord]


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
    except ZoneInfoNotFoundError, ValueError:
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
    except ZoneInfoNotFoundError, ValueError:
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
    except ZoneInfoNotFoundError, ValueError:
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
