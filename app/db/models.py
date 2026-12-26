"""Dataclasses, constants, and UTC timestamp helpers for SQLite persistence."""

from dataclasses import dataclass
from datetime import UTC, datetime

INVITE_TOKEN_PURGE_DAYS = 30
SQLITE_BUSY_TIMEOUT_MS = 5000
_SQLITE_DELETE_CHUNK_SIZE = 500
UNSET = object()


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@dataclass(slots=True)
class UserRecord:
    telegram_user_id: int
    role: str
    username: str | None
    display_name: str | None
    language_code: str | None
    language_name: str | None
    iana_timezone: str | None
    weekly_summary_enabled: bool
    weekly_summary_day_of_week: int | None
    weekly_summary_hour: int | None
    weekly_summary_minute: int | None
    last_weekly_summary_key: str | None
    privacy_accepted_at: datetime | None
    created_at: datetime
    updated_at: datetime
    last_announced_at: datetime | None = None
    coach_persona: str = "gentle_nutritionist"
    coach_custom_prompt: str | None = None
    coach_history_feedback_enabled: bool = False
    coach_life_impact_enabled: bool = False


@dataclass(slots=True)
class InviteTokenRecord:
    token_hash: str
    created_by: int
    label: str
    expires_at: datetime
    used_by: int | None
    used_at: datetime | None
    created_at: datetime


@dataclass(slots=True)
class OAuthTokenRecord:
    telegram_user_id: int
    access_token: str
    refresh_token: str
    expires_at: datetime
    refresh_issued_at: datetime
    scope: str
    expiry_alert_sent: bool


@dataclass(slots=True)
class MealDraftRecord:
    id: int
    telegram_user_id: int
    chat_id: int
    preview_message_id: int | None
    status: str
    granularity_mode: str
    draft_json: str
    message_history_json: str | None
    created_at: datetime
    updated_at: datetime
    expires_at: datetime


@dataclass(slots=True)
class LoggedEntryRecord:
    id: int
    draft_id: int | None
    telegram_user_id: int
    data_type: str
    resource_names: list[str]
    summary_text: str
    created_at: datetime
    coach_tip: str = ""
    meal_type: str = ""


@dataclass(slots=True)
class RecentCoachTip:
    """Saved meal coach tip hydrated for short-term meal and chat consistency memory."""

    created_at: datetime
    summary_text: str
    meal_type: str
    coach_tip: str


@dataclass(slots=True)
class PendingAnnouncementRecord:
    """Queued /announce message waiting for the recipient's local business hours."""

    id: int
    telegram_user_id: int
    message_text: str
    deliver_after: datetime
    created_at: datetime


@dataclass(slots=True)
class UserProfileRecord:
    telegram_user_id: int
    goal: str
    dietary_preferences: str
    restrictions: str
    notes: str
    updated_at: datetime
    routine_and_training: str = ""
    active_plan: str = ""


@dataclass(slots=True)
class CleanupStats:
    """Summary of rows purged by periodic maintenance."""

    deleted_drafts: int
    deleted_logged_entries: int
    deleted_invite_tokens: int
    deleted_oauth_states: int
    deleted_pending_announcements: int = 0
    deleted_telemetry_events: int = 0


@dataclass(frozen=True, slots=True)
class OnboardingFunnelStats:
    """Aggregate onboarding progression counts across registered users."""

    registered_users: int
    llm_configured_users: int
    google_health_connected_users: int


@dataclass(frozen=True, slots=True)
class ActiveUsersStats:
    """Unique active user counts derived from telemetry events."""

    active_24h: int
    active_7d: int
    active_30d: int


@dataclass(frozen=True, slots=True)
class FlowTelemetryStats:
    """Per-event-type latency, reliability, and token usage aggregates."""

    event_type: str
    total_count: int
    ok_count: int
    error_count: int
    retry_queued_count: int
    fallback_count: int
    p50_latency_ms: int | None
    p95_latency_ms: int | None
    avg_input_tokens: float | None
    avg_output_tokens: float | None
    timeout_count: int = 0


@dataclass(frozen=True, slots=True)
class TelemetryWindowStats:
    """Consolidated telemetry snapshot for an admin ``/stats`` reporting window."""

    days: int
    feature_counts: dict[str, int]
    flows: tuple[FlowTelemetryStats, ...]
    retry_queued: int
    retry_recovered: int
    retry_failed: int
    fallback_triggers: int
