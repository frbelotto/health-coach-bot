"""Async user ContextVars, canonical telemetry event types, and observability hub."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class TelemetryEventType(StrEnum):
    """Canonical event types persisted in ``telemetry_events`` (single emitter each).

    Intent:
        Provide one shared vocabulary across AI runners, Telegram handlers,
        and retry lifecycle hooks so ``/stats`` never double-counts events.
    """

    ROUTER = "router"
    MEAL_PHOTO = "meal_photo"
    MEAL_AUDIO = "meal_audio"
    MEAL_TEXT = "meal_text"
    BARCODE_SCALE = "barcode_scale"
    MEAL_REFINE = "meal_refine"
    COACH_CHAT = "coach_chat"
    STRATEGY_PLAN = "strategy_plan"
    WEEKLY_SUMMARY = "weekly_summary"
    CMD_TODAY = "cmd_today"
    BARCODE_LOOKUP = "barcode_lookup"
    FEEDBACK_SENT = "feedback_sent"
    RETRY_QUEUED = "retry_queued"
    RETRY_RECOVERED = "retry_recovered"
    RETRY_FAILED = "retry_failed"


class TelemetryStatus(StrEnum):
    """Allowed outcome values for ``telemetry_events.status``."""

    OK = "ok"
    ERROR = "error"
    RETRY_QUEUED = "retry_queued"
    FALLBACK = "fallback"


type TelemetryRecorderFn = Callable[..., Awaitable[None]]


@dataclass(slots=True)
class ObservabilityHub:
    """L0 dispatch hub connecting user-scoped diagnostics and metadata telemetry.

    Intent:
        Allow L2 (AI) and L4 (Telegram/jobs/retry) code to emit telemetry and
        lean interaction traces without importing ``app.db`` or ``app.telegram``.

    Constraints:
        - Must never raise on diagnostic buffering when suppression is active.
        - ``telemetry_recorder`` supplied at composition root is responsible for
          narrowly handling expected runtime persistence errors.
    """

    diagnostics: Any | None = None
    telemetry_recorder: TelemetryRecorderFn | None = None

    async def emit_telemetry(
        self,
        *,
        telegram_user_id: int | None,
        event_type: TelemetryEventType | str,
        status: TelemetryStatus | str,
        latency_ms: int | None = None,
        provider: str | None = None,
        model_name: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        error_kind: str | None = None,
    ) -> None:
        """Emit a single metadata-only telemetry event when a recorder is configured."""
        if self.telemetry_recorder is None:
            return
        await self.telemetry_recorder(
            telegram_user_id=telegram_user_id,
            event_type=str(event_type),
            status=str(status),
            latency_ms=latency_ms,
            provider=provider,
            model_name=model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            error_kind=error_kind,
        )

    def record_interaction(
        self,
        *,
        user_id: int | None,
        flow: str,
        provider: str | None = None,
        model: str | None = None,
        fallback_used: bool = False,
        status: str = "ok",
        error_kind: str | None = None,
        error_summary: str | None = None,
        user_input_excerpt: str | None = None,
        bot_output_excerpt: str | None = None,
    ) -> None:
        """Record a lean redacted interaction trace when diagnostics are active and unsuppressed."""
        if self.diagnostics is None or user_id is None or suppress_diagnostics_capture.get():
            return
        self.diagnostics.record_interaction(
            user_id,
            flow=flow,
            provider=provider,
            model=model,
            fallback_used=fallback_used,
            status=status,
            error_kind=error_kind,
            error_summary=error_summary,
            user_input_excerpt=user_input_excerpt,
            bot_output_excerpt=bot_output_excerpt,
        )


current_user_id: ContextVar[int | None] = ContextVar("current_user_id", default=None)
suppress_diagnostics_capture: ContextVar[bool] = ContextVar(
    "suppress_diagnostics_capture", default=False
)
current_observability_hub: ContextVar[ObservabilityHub | None] = ContextVar(
    "current_observability_hub", default=None
)
_current_ai_fallback_flag: ContextVar[list[bool] | None] = ContextVar(
    "_current_ai_fallback_flag", default=None
)


@contextmanager
def bind_user_context(
    user_id: int | None,
    *,
    hub: ObservabilityHub | None = None,
) -> Iterator[None]:
    """Bind the active Telegram user ID (and optional hub) to the current async context.

    Intent:
        Ensure concurrent updates, retry tasks, and background jobs attribute
        log records and AI traces strictly to the owning user.

    Constraints:
        - Always restores previous ContextVar tokens on exit, even on exceptions.
    """
    uid_token = current_user_id.set(user_id)
    hub_token = current_observability_hub.set(hub) if hub is not None else None
    try:
        yield
    finally:
        if hub_token is not None:
            current_observability_hub.reset(hub_token)
        current_user_id.reset(uid_token)


@contextmanager
def suppress_diagnostics() -> Iterator[None]:
    """Temporarily disable in-memory log and interaction capture in this async context.

    Intent:
        Guarantee sensitive flows (``/llm`` API-key intake and ``/oauth/callback``)
        never record raw logs or inputs into per-user diagnostic buffers.
    """
    token = suppress_diagnostics_capture.set(True)
    try:
        yield
    finally:
        suppress_diagnostics_capture.reset(token)


@contextmanager
def track_ai_fallback() -> Iterator[list[bool]]:
    """Track whether ``FallbackModel`` advanced to a secondary model in the active run."""
    flag = [False]
    token = _current_ai_fallback_flag.set(flag)
    try:
        yield flag
    finally:
        _current_ai_fallback_flag.reset(token)


def mark_ai_fallback_triggered() -> None:
    """Set the active AI fallback flag to ``True`` if a fallback tracker is bound."""
    flag = _current_ai_fallback_flag.get()
    if flag is not None:
        flag[0] = True
