"""Constants, status enum, and task model for the in-memory AI retry queue."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from app.i18n.service import I18nLike

AI_RETRY_DELAYS_SECONDS: tuple[int, ...] = (120, 300, 900, 1800, 3600)
AI_RETRY_JITTER_RATIO: float = 0.10
AI_RETRY_MAX_PENDING_PER_USER: int = 5
AI_RETRY_MAX_GLOBAL_PENDING: int = 100
AI_RETRY_MANUAL_TTL_HOURS: int = 24
AI_RETRY_MAX_CONCURRENCY: int = 3

RetryOperation = Callable[[bool], Awaitable[str | None]]
TerminalCallback = Callable[[str], Awaitable[None]]


class RetryTaskStatus(StrEnum):
    """Lifecycle states of a queued AI retry task."""

    PENDING = "pending"
    PROCESSING = "processing"
    AWAITING_MANUAL = "awaiting_manual"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    EXPIRED = "expired"


ACTIVE_STATUSES: frozenset[RetryTaskStatus] = frozenset(
    {RetryTaskStatus.PENDING, RetryTaskStatus.PROCESSING, RetryTaskStatus.AWAITING_MANUAL}
)


@dataclass(slots=True)
class RetryTask:
    """In-memory handle for a queued AI closure awaiting recovery."""

    task_id: str
    telegram_user_id: int
    chat_id: int
    task_label: str
    original_message_id: int | None
    operation: RetryOperation | None
    dedup_key: str | None = None
    draft_id: int | None = None
    status_message_id: int | None = None
    status: RetryTaskStatus = RetryTaskStatus.PENDING
    attempt_count: int = 0
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    scheduled_job: Any = None
    owner_i18n: I18nLike | None = None
    on_terminal: TerminalCallback | None = None
    running_task: asyncio.Task[Any] | None = None
