from enum import StrEnum

from pydantic import BaseModel, ConfigDict
from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelHTTPError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelServerError,
    ModelTimeoutError,
    ModelUnavailableError,
    RunTimedOut,
)


class AIErrorAction(StrEnum):
    """Recovery action recommended for an AI provider exception."""

    AUTO_RETRY = "auto_retry"
    MANUAL_RETRY = "manual_retry"
    NONE = "none"


class AIErrorKind(StrEnum):
    """Normalized category of an AI provider failure."""

    HIGH_DEMAND = "high_demand"
    RATE_LIMIT = "rate_limit"
    QUOTA_EXCEEDED = "quota_exceeded"
    INVALID_API_KEY = "invalid_api_key"
    SERVER_ERROR = "server_error"
    CONNECTION = "connection"
    PERMANENT = "permanent"


class AIErrorClassification(BaseModel):
    """Structured classification of an AI exception for logging and retry routing."""

    model_config = ConfigDict(frozen=True)

    action: AIErrorAction
    kind: AIErrorKind
    log_summary: str


_PRIORITY: frozendict[AIErrorKind, int] = frozendict(
    {
        AIErrorKind.HIGH_DEMAND: 4,
        AIErrorKind.RATE_LIMIT: 3,
        AIErrorKind.SERVER_ERROR: 2,
        AIErrorKind.CONNECTION: 1,
    }
)
_HTTP_KIND_MAP: frozendict[int, AIErrorKind] = frozendict(
    {
        503: AIErrorKind.HIGH_DEMAND,
        429: AIErrorKind.RATE_LIMIT,
        500: AIErrorKind.SERVER_ERROR,
        502: AIErrorKind.SERVER_ERROR,
        504: AIErrorKind.SERVER_ERROR,
        408: AIErrorKind.CONNECTION,
    }
)
_TYPE_CLASS_MAP: tuple[tuple[type[BaseException], AIErrorAction, AIErrorKind], ...] = (
    (ModelUnavailableError, AIErrorAction.AUTO_RETRY, AIErrorKind.HIGH_DEMAND),
    (ModelRateLimitError, AIErrorAction.AUTO_RETRY, AIErrorKind.RATE_LIMIT),
    (ModelQuotaExceededError, AIErrorAction.MANUAL_RETRY, AIErrorKind.QUOTA_EXCEEDED),
    (ModelServerError, AIErrorAction.AUTO_RETRY, AIErrorKind.SERVER_ERROR),
    (ModelConnectionError, AIErrorAction.AUTO_RETRY, AIErrorKind.CONNECTION),
    (ModelTimeoutError, AIErrorAction.AUTO_RETRY, AIErrorKind.CONNECTION),
    (RunTimedOut, AIErrorAction.AUTO_RETRY, AIErrorKind.CONNECTION),
    (TimeoutError, AIErrorAction.AUTO_RETRY, AIErrorKind.CONNECTION),
)
_TIMEOUT_TYPES = (TimeoutError, ModelTimeoutError, RunTimedOut)
_AUTH_ERROR_MARKERS = (
    "api_key_invalid",
    "api key not valid",
    "invalid api key",
    "invalid_api_key",
    "incorrect api key",
    "authentication_error",
    "invalid x-api-key",
    "unauthorized",
    "invalid_authentication",
)


def _iter_leaves(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for sub in exc.exceptions for leaf in _iter_leaves(sub)] or [exc]
    return [exc]


def _classify_leaf(exc: BaseException) -> tuple[AIErrorAction, AIErrorKind, str]:
    model = getattr(exc, "model_name", None)
    status = getattr(exc, "status_code", None)
    detail = str(status) if isinstance(status, int) and status > 0 else exc.__class__.__name__
    label = f"{model.strip()}={detail}" if isinstance(model, str) and model.strip() else detail

    for exc_type, action, kind in _TYPE_CLASS_MAP:
        if isinstance(exc, exc_type):
            return action, kind, label
    if isinstance(exc, ModelHTTPError):
        if exc.status_code in (401, 403):
            return AIErrorAction.NONE, AIErrorKind.INVALID_API_KEY, label
        if mapped := _HTTP_KIND_MAP.get(exc.status_code):
            return AIErrorAction.AUTO_RETRY, mapped, label
    err_lower = str(exc).lower()
    if any(marker in err_lower for marker in _AUTH_ERROR_MARKERS):
        return AIErrorAction.NONE, AIErrorKind.INVALID_API_KEY, label
    return AIErrorAction.NONE, AIErrorKind.PERMANENT, label


def classify_ai_error(exc: BaseException) -> AIErrorClassification:
    """Classify an AI exception (including FallbackExceptionGroup) for retry handling."""
    classified = [_classify_leaf(leaf) for leaf in _iter_leaves(exc)]
    summary = ", ".join(label for _, _, label in classified)

    auto_kinds = [kind for action, kind, _ in classified if action == AIErrorAction.AUTO_RETRY]
    if auto_kinds:
        return AIErrorClassification(
            action=AIErrorAction.AUTO_RETRY,
            kind=max(auto_kinds, key=lambda k: _PRIORITY.get(k, 0)),
            log_summary=summary,
        )
    if any(action == AIErrorAction.MANUAL_RETRY for action, _, _ in classified):
        return AIErrorClassification(
            action=AIErrorAction.MANUAL_RETRY,
            kind=AIErrorKind.QUOTA_EXCEEDED,
            log_summary=summary,
        )
    if any(kind == AIErrorKind.INVALID_API_KEY for _, kind, _ in classified):
        return AIErrorClassification(
            action=AIErrorAction.NONE,
            kind=AIErrorKind.INVALID_API_KEY,
            log_summary=summary,
        )
    return AIErrorClassification(
        action=AIErrorAction.NONE,
        kind=AIErrorKind.PERMANENT,
        log_summary=summary,
    )


def is_timeout_error(exc: BaseException) -> bool:
    """Return True when an exception (or every leaf in a group) represents a timeout."""
    if isinstance(exc, _TIMEOUT_TYPES):
        return True
    leaves = _iter_leaves(exc)
    return bool(leaves) and all(
        isinstance(leaf, _TIMEOUT_TYPES)
        or (isinstance(leaf, ModelHTTPError) and leaf.status_code == 408)
        for leaf in leaves
    )


def format_delay_label(seconds: int) -> str:
    """Format a retry delay in seconds into a compact human-readable duration."""
    clamped = max(int(seconds), 1)
    if clamped < 60:
        return f"{clamped}s"
    if clamped % 3600 == 0:
        return f"{clamped // 3600}h"
    return f"{max(round(clamped / 60), 1)} min"
