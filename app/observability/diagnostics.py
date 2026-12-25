"""RAM-only, user-scoped diagnostic ring buffers and feedback bundle builder."""

import json
import logging
import uuid
from collections import deque
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.observability.context import current_user_id, suppress_diagnostics_capture
from app.observability.redaction import redact_excerpt, redact_secrets

DEFAULT_MAX_LOGS_PER_USER = 80
DEFAULT_MAX_INTERACTIONS_PER_USER = 8
DEFAULT_DIAGNOSTICS_TTL_MINUTES = 60
_MAX_LOG_MESSAGE_CHARS = 500
_MAX_INTERACTION_EXCERPT_CHARS = 1500

_in_log_buffer_emit: ContextVar[bool] = ContextVar("_in_log_buffer_emit", default=False)


@dataclass(frozen=True, slots=True)
class LogEntry:
    """Single redacted log record retained briefly in RAM for one user."""

    timestamp_utc: str
    level: str
    logger_name: str
    message: str


@dataclass(frozen=True, slots=True)
class InteractionTrace:
    """Compact, redacted trace of one AI or command interaction for a user."""

    timestamp_utc: str
    flow: str
    provider: str | None
    model: str | None
    fallback_used: bool
    status: str
    error_kind: str | None
    error_summary: str | None
    user_input_excerpt: str | None
    bot_output_excerpt: str | None


class DiagnosticsService:
    """Bounded, TTL-pruned, RAM-only per-user log and interaction ring buffers.

    Intent:
        Give ``/feedback`` enough recent user-scoped technical context to debug
        real issues without persisting logs to disk, writing extra SQLite tables,
        or cross-contaminating tenants.

    Constraints:
        - Strictly in-memory: must never perform disk or database I/O.
        - All messages and excerpts are secret-redacted before storage.
        - Empty user buckets are evicted on prune and ``clear_user`` so idle or
          offboarded users retain zero memory.
    """

    def __init__(
        self,
        *,
        max_logs_per_user: int = DEFAULT_MAX_LOGS_PER_USER,
        max_interactions_per_user: int = DEFAULT_MAX_INTERACTIONS_PER_USER,
        ttl_minutes: int = DEFAULT_DIAGNOSTICS_TTL_MINUTES,
    ) -> None:
        self._max_logs = max(max_logs_per_user, 1)
        self._max_interactions = max(max_interactions_per_user, 1)
        self._ttl = timedelta(minutes=max(ttl_minutes, 1))
        self._logs: dict[int, deque[tuple[datetime, LogEntry]]] = {}
        self._interactions: dict[int, deque[tuple[datetime, InteractionTrace]]] = {}

    def record_log(
        self,
        user_id: int,
        *,
        level: str,
        logger_name: str,
        message: str,
        timestamp_utc: datetime | None = None,
    ) -> None:
        """Append a redacted, bounded log entry strictly into ``user_id``'s ring buffer."""
        ts = (timestamp_utc or datetime.now(UTC)).astimezone(UTC)
        safe_msg = redact_excerpt(message, max_chars=_MAX_LOG_MESSAGE_CHARS) or ""
        entry = LogEntry(
            timestamp_utc=ts.isoformat(),
            level=level,
            logger_name=logger_name,
            message=safe_msg,
        )
        bucket = self._logs.get(user_id)
        if bucket is None:
            bucket = deque(maxlen=self._max_logs)
            self._logs[user_id] = bucket
        bucket.append((ts, entry))

    def record_interaction(
        self,
        user_id: int,
        *,
        flow: str,
        provider: str | None = None,
        model: str | None = None,
        fallback_used: bool = False,
        status: str = "ok",
        error_kind: str | None = None,
        error_summary: str | None = None,
        user_input_excerpt: str | None = None,
        bot_output_excerpt: str | None = None,
        timestamp_utc: datetime | None = None,
    ) -> None:
        """Append a lean, redacted interaction trace into ``user_id``'s ring buffer."""
        ts = (timestamp_utc or datetime.now(UTC)).astimezone(UTC)
        trace = InteractionTrace(
            timestamp_utc=ts.isoformat(),
            flow=flow,
            provider=provider,
            model=model,
            fallback_used=fallback_used,
            status=status,
            error_kind=error_kind,
            error_summary=redact_excerpt(error_summary, max_chars=300),
            user_input_excerpt=redact_excerpt(
                user_input_excerpt, max_chars=_MAX_INTERACTION_EXCERPT_CHARS
            ),
            bot_output_excerpt=redact_excerpt(
                bot_output_excerpt, max_chars=_MAX_INTERACTION_EXCERPT_CHARS
            ),
        )
        bucket = self._interactions.get(user_id)
        if bucket is None:
            bucket = deque(maxlen=self._max_interactions)
            self._interactions[user_id] = bucket
        bucket.append((ts, trace))

    def _prune_bucket_map(
        self,
        store: dict[int, deque[tuple[datetime, Any]]],
        cutoff: datetime,
        *,
        user_id: int | None = None,
    ) -> int:
        target_ids = [user_id] if user_id is not None else list(store.keys())
        removed = 0
        for uid in target_ids:
            bucket = store.get(uid)
            if bucket is None:
                continue
            while bucket and bucket[0][0] < cutoff:
                bucket.popleft()
                removed += 1
            if not bucket:
                store.pop(uid, None)
        return removed

    def prune_expired(self, *, now_utc: datetime | None = None) -> int:
        """Evict expired log and interaction records across all users."""
        cutoff = (now_utc or datetime.now(UTC)).astimezone(UTC) - self._ttl
        return self._prune_bucket_map(self._logs, cutoff) + self._prune_bucket_map(
            self._interactions, cutoff
        )

    def get_user_snapshot(
        self,
        user_id: int,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[list[LogEntry], list[InteractionTrace]]:
        """Prune expired entries for ``user_id`` and return chronological copies."""
        cutoff = (now_utc or datetime.now(UTC)).astimezone(UTC) - self._ttl
        self._prune_bucket_map(self._logs, cutoff, user_id=user_id)
        self._prune_bucket_map(self._interactions, cutoff, user_id=user_id)
        logs = [entry for _ts, entry in self._logs.get(user_id, ())]
        interactions = [trace for _ts, trace in self._interactions.get(user_id, ())]
        return logs, interactions

    def clear_user(self, user_id: int) -> None:
        """Immediately wipe all in-memory logs and interaction traces for ``user_id``."""
        self._logs.pop(user_id, None)
        self._interactions.pop(user_id, None)


class UserLogBufferHandler(logging.Handler):
    """Logging handler capturing high-signal, user-scoped records into RAM.

    Intent:
        Attach to the root logger so ``/feedback`` bundles include recent logs
        emitted while processing the requesting user's update or retry job.

    Constraints:
        - Drops records when no ``current_user_id`` is bound or when
          ``suppress_diagnostics_capture`` is active.
        - Captures ``INFO+`` for ``app.*`` loggers and ``WARNING+`` for external
          libraries to avoid filling the bounded ring buffer with noise.
        - Guarded against re-entrancy so formatting errors can never recurse.
    """

    def __init__(self, diagnostics: DiagnosticsService) -> None:
        super().__init__(level=logging.INFO)
        self.diagnostics = diagnostics

    def emit(self, record: logging.LogRecord) -> None:
        """Buffer a single log record if attributed to an active, unsuppressed user."""
        if _in_log_buffer_emit.get() or suppress_diagnostics_capture.get():
            return
        user_id = current_user_id.get()
        if user_id is None:
            return
        if not record.name.startswith("app.") and record.levelno < logging.WARNING:
            return

        token = _in_log_buffer_emit.set(True)
        try:
            message = record.getMessage()
            if record.exc_info and record.exc_info[0] is not None:
                exc_name = record.exc_info[0].__name__
                message = f"{message} (exc={exc_name})"
            ts = datetime.fromtimestamp(record.created, tz=UTC)
            self.diagnostics.record_log(
                user_id,
                level=record.levelname,
                logger_name=record.name,
                message=message,
                timestamp_utc=ts,
            )
        except Exception:
            # Never log from inside a logging.Handler to prevent infinite recursion.
            return
        finally:
            _in_log_buffer_emit.reset(token)


def build_feedback_bundle(
    *,
    feedback_text: str,
    logs: list[LogEntry],
    interactions: list[InteractionTrace],
    app_version: str,
    user_locale: str | None,
    user_timezone: str | None,
    byok_provider: str | None,
    byok_models: dict[str, Any] | None,
    coach_persona: str,
    coach_history_feedback_enabled: bool,
    coach_life_impact_enabled: bool,
    has_custom_prompt: bool,
    google_health_connected: bool,
    active_retry_tasks: int,
    report_id: str | None = None,
    created_at_utc: datetime | None = None,
) -> tuple[bytes, bool]:
    """Serialize a sanitized UTF-8 JSON diagnostic attachment strictly in memory.

    Returns:
        Tuple of ``(json_bytes, buffers_empty)``.

    Constraints:
        - Must never include binary media, API keys, raw system prompts, or
          raw Google Health JSON snapshots.
        - Runs a final defensive ``redact_secrets`` pass over the serialized JSON.
    """
    now = (created_at_utc or datetime.now(UTC)).astimezone(UTC)
    buffers_empty = not logs and not interactions
    payload = {
        "report_id": report_id or uuid.uuid4().hex[:12],
        "created_at_utc": now.isoformat(),
        "app_version": app_version,
        "user_locale": user_locale,
        "user_timezone": user_timezone,
        "byok_provider": byok_provider,
        "byok_models": byok_models or {},
        "coach_persona": coach_persona,
        "coach_history_feedback_enabled": coach_history_feedback_enabled,
        "coach_life_impact_enabled": coach_life_impact_enabled,
        "has_custom_prompt": has_custom_prompt,
        "google_health_connected": google_health_connected,
        "active_retry_tasks": active_retry_tasks,
        "buffers_empty": buffers_empty,
        "feedback_text": feedback_text,
        "recent_interactions": [asdict(item) for item in interactions],
        "recent_logs": [asdict(entry) for entry in logs],
    }
    serialized = json.dumps(payload, indent=2, ensure_ascii=False)
    redacted_json = redact_secrets(serialized)
    return redacted_json.encode("utf-8"), buffers_empty
