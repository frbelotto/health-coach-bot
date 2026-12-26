"""Asynchronous SQLite persistence package preserving the unified Database facade."""

from app.db.base import DatabaseBase
from app.db.crypto import hash_invite_token, hash_oauth_state
from app.db.invites import InvitesMixin
from app.db.meals import MealsMixin
from app.db.messaging import MessagingMixin
from app.db.models import (
    INVITE_TOKEN_PURGE_DAYS,
    SQLITE_BUSY_TIMEOUT_MS,
    ActiveUsersStats,
    CleanupStats,
    FlowTelemetryStats,
    InviteTokenRecord,
    LoggedEntryRecord,
    MealDraftRecord,
    OAuthTokenRecord,
    OnboardingFunnelStats,
    PendingAnnouncementRecord,
    RecentCoachTip,
    TelemetryWindowStats,
    UserProfileRecord,
    UserRecord,
)
from app.db.oauth import OAuthMixin
from app.db.profiles import ProfilesMixin
from app.db.telemetry import TelemetryMixin
from app.db.users import UsersMixin


class Database(
    UsersMixin,
    InvitesMixin,
    ProfilesMixin,
    OAuthMixin,
    MealsMixin,
    MessagingMixin,
    TelemetryMixin,
    DatabaseBase,
):
    """Unified async SQLite persistence facade across all application domains."""


__all__ = [
    "INVITE_TOKEN_PURGE_DAYS",
    "SQLITE_BUSY_TIMEOUT_MS",
    "ActiveUsersStats",
    "CleanupStats",
    "Database",
    "FlowTelemetryStats",
    "InviteTokenRecord",
    "LoggedEntryRecord",
    "MealDraftRecord",
    "OAuthTokenRecord",
    "OnboardingFunnelStats",
    "PendingAnnouncementRecord",
    "RecentCoachTip",
    "TelemetryWindowStats",
    "UserProfileRecord",
    "UserRecord",
    "hash_invite_token",
    "hash_oauth_state",
]
