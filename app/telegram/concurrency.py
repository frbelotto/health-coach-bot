from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

TELEGRAM_CONCURRENT_UPDATES: int = 16
USER_LOCKS_KEY: str = "user_locks"


class UserLockManager:
    """Per-user asyncio lock registry with automatic cleanup for idle users.

    Intent:
        Serialize stateful Telegram operations and background retries for the
        same user while allowing different users to execute concurrently.

    Constraints:
        - Idle lock entries are removed automatically once the last waiter exits
          and the lock is no longer held.
        - ``discard()`` never removes a lock that is currently held or awaited.
    """

    def __init__(self) -> None:
        self._locks: dict[int, asyncio.Lock] = {}
        self._waiters: dict[int, int] = {}

    @asynccontextmanager
    async def acquire(self, user_id: int) -> AsyncIterator[None]:
        """Acquire the per-user lock and clean up tracking state when idle."""
        lock = self._locks.setdefault(user_id, asyncio.Lock())
        self._waiters[user_id] = self._waiters.get(user_id, 0) + 1
        try:
            async with lock:
                yield
        finally:
            remaining = self._waiters.get(user_id, 1) - 1
            if remaining <= 0:
                self._waiters.pop(user_id, None)
                if not lock.locked():
                    self._locks.pop(user_id, None)
            else:
                self._waiters[user_id] = remaining

    def discard(self, user_id: int) -> None:
        """Remove an idle user lock entry safely (hook for /delete_data and /revoke)."""
        if self._waiters.get(user_id, 0) > 0:
            return
        lock = self._locks.get(user_id)
        if lock is not None and lock.locked():
            return
        self._waiters.pop(user_id, None)
        self._locks.pop(user_id, None)

    def active_lock_count(self) -> int:
        """Return the number of currently tracked per-user lock entries."""
        return len(self._locks)


def get_user_locks(bot_data: dict[str, Any] | None) -> UserLockManager:
    """Resolve the shared UserLockManager from bot_data or its RetryQueueService.

    Intent:
        Ensure handlers, callbacks, and ``RetryQueueService`` share a single
        lock registry per application instance, including in unit tests that
        only populate ``bot_data['retry_queue']``.
    """
    if isinstance(bot_data, dict):
        existing = bot_data.get(USER_LOCKS_KEY)
        if isinstance(existing, UserLockManager):
            return existing
        retry_queue = bot_data.get("retry_queue")
        rq_locks = getattr(retry_queue, "user_locks", None)
        if isinstance(rq_locks, UserLockManager):
            bot_data[USER_LOCKS_KEY] = rq_locks
            return rq_locks
        manager = UserLockManager()
        bot_data[USER_LOCKS_KEY] = manager
        return manager
    return UserLockManager()
