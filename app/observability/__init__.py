"""L0 observability primitives: secret redaction, user ContextVars, and RAM diagnostics."""

from app.observability.context import (
    ObservabilityHub,
    TelemetryEventType,
    TelemetryRecorderFn,
    TelemetryStatus,
    bind_user_context,
    current_observability_hub,
    current_user_id,
    mark_ai_fallback_triggered,
    suppress_diagnostics,
    suppress_diagnostics_capture,
    track_ai_fallback,
)
from app.observability.diagnostics import (
    DEFAULT_DIAGNOSTICS_TTL_MINUTES,
    DEFAULT_MAX_INTERACTIONS_PER_USER,
    DEFAULT_MAX_LOGS_PER_USER,
    DiagnosticsService,
    InteractionTrace,
    LogEntry,
    UserLogBufferHandler,
    build_feedback_bundle,
)
from app.observability.redaction import (
    REDACTED,
    clear_runtime_secrets,
    redact_excerpt,
    redact_secrets,
    register_runtime_secrets,
)

__all__ = [
    "DEFAULT_DIAGNOSTICS_TTL_MINUTES",
    "DEFAULT_MAX_INTERACTIONS_PER_USER",
    "DEFAULT_MAX_LOGS_PER_USER",
    "REDACTED",
    "DiagnosticsService",
    "InteractionTrace",
    "LogEntry",
    "ObservabilityHub",
    "TelemetryEventType",
    "TelemetryRecorderFn",
    "TelemetryStatus",
    "UserLogBufferHandler",
    "bind_user_context",
    "build_feedback_bundle",
    "clear_runtime_secrets",
    "current_observability_hub",
    "current_user_id",
    "mark_ai_fallback_triggered",
    "redact_excerpt",
    "redact_secrets",
    "register_runtime_secrets",
    "suppress_diagnostics",
    "suppress_diagnostics_capture",
    "track_ai_fallback",
]
