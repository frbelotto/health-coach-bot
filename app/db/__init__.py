"""Asynchronous SQLite persistence package preserving the unified Database facade."""

from __future__ import annotations

from app.db.base import DatabaseBase
from app.db.crypto import hash_invite_token, hash_oauth_state
from app.db.invites import InvitesMixin
from app.db.meals import MealsMixin
from app.db.messaging import MessagingMixin
from app.db.models import (
    INVITE_TOKEN_PURGE_DAYS,
    SQLITE_BUSY_TIMEOUT_MS,
    CleanupStats,
    InviteTokenRecord,
    LoggedEntryRecord,
    MealDraftRecord,
    OAuthTokenRecord,
    PendingAnnouncementRecord,
    RecentCoachTip,
    UserProfileRecord,
    UserRecord,
)
from app.db.oauth import OAuthMixin
from app.db.profiles import ProfilesMixin
from app.db.users import UsersMixin


class Database(
    UsersMixin,
    InvitesMixin,
    ProfilesMixin,
    OAuthMixin,
    MealsMixin,
    MessagingMixin,
    DatabaseBase,
):
    """Unified async SQLite persistence facade across all application domains."""


__all__ = [
    "INVITE_TOKEN_PURGE_DAYS",
    "SQLITE_BUSY_TIMEOUT_MS",
    "CleanupStats",
    "Database",
    "InviteTokenRecord",
    "LoggedEntryRecord",
    "MealDraftRecord",
    "OAuthTokenRecord",
    "PendingAnnouncementRecord",
    "RecentCoachTip",
    "UserProfileRecord",
    "UserRecord",
    "hash_invite_token",
    "hash_oauth_state",
]
