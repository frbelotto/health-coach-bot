"""Single owner for ephemeral per-user Telegram runtime state in ``bot_data``.

Intent:
    Eliminate duplicated state keys, schema/TTL drift, dual-lock races, and
    divergent offboarding/cancellation lists across Telegram handlers.

Constraints:
    - All mutations to per-user state dicts assume the caller holds
      ``UserLockManager.acquire(user_id)`` (no internal ``asyncio.Lock`` objects).
    - Leaf module: must not import feature modules, ``handlers``, or ``callbacks``.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from telegram import BotCommandScopeChat
from telegram.error import TelegramError

from app.llm_types import AllowedProvider

if TYPE_CHECKING:
    from app.db import Database
    from app.telegram.retry import RetryQueueService

logger = logging.getLogger(__name__)

ONBOARDING_STATES_KEY = "onboarding_states"
LLM_SETUP_STATES_KEY = "llm_setup_states"
WEEKLY_TIME_STATES_KEY = "weekly_time_states"
CUSTOM_PERSONA_STATES_KEY = "custom_persona_states"
ADMIN_ANNOUNCE_STATES_KEY = "admin_announce_states"
ADMIN_ANNOUNCE_DRAFTS_KEY = "admin_announce_drafts"
FEEDBACK_STATES_KEY = "feedback_states"
FEEDBACK_DRAFTS_KEY = "feedback_drafts"
FEEDBACK_COOLDOWN_KEY = "feedback_cooldowns"
BARCODE_PENDING_KEY = "barcode_pending"
IN_FLIGHT_DRAFT_IDS_KEY = "in_flight_draft_ids"
FINALIZED_CALLBACKS_KEY = "finalized_callback_actions"
SYNCED_COMMAND_HASHES_KEY = "synced_command_hashes"

EPHEMERAL_STATE_TTL = timedelta(minutes=10)
BARCODE_PENDING_TTL = timedelta(minutes=5)
LLM_SETUP_STATE_TTL = timedelta(minutes=15)
ANNOUNCE_STATE_TTL = timedelta(minutes=10)
FEEDBACK_STATE_TTL = timedelta(minutes=10)
FEEDBACK_DRAFT_TTL = timedelta(minutes=20)
_MAX_FINALIZED_CALLBACKS = 500

_TTL_TEXT_STATE_KEYS = (
    WEEKLY_TIME_STATES_KEY,
    CUSTOM_PERSONA_STATES_KEY,
    BARCODE_PENDING_KEY,
    ADMIN_ANNOUNCE_STATES_KEY,
    FEEDBACK_STATES_KEY,
    LLM_SETUP_STATES_KEY,
)

_ALL_PER_USER_STATE_KEYS = (
    ONBOARDING_STATES_KEY,
    LLM_SETUP_STATES_KEY,
    WEEKLY_TIME_STATES_KEY,
    CUSTOM_PERSONA_STATES_KEY,
    ADMIN_ANNOUNCE_STATES_KEY,
    FEEDBACK_STATES_KEY,
    FEEDBACK_COOLDOWN_KEY,
    BARCODE_PENDING_KEY,
    SYNCED_COMMAND_HASHES_KEY,
)


@dataclass(slots=True)
class OnboardingState:
    """Ephemeral per-user onboarding/reconfiguration state kept in memory until confirmed."""

    stage: Literal["idle", "awaiting_input", "awaiting_confirmation"] = "idle"
    mode: Literal["initial", "reconfigure"] = "initial"
    language_code: str | None = None
    language_name: str | None = None
    iana_timezone: str | None = None

    def reset(self) -> None:
        self.stage = "idle"
        self.mode = "initial"
        self.language_code = None
        self.language_name = None
        self.iana_timezone = None


@dataclass(slots=True)
class LlmSetupState:
    """Ephemeral per-user state for interactive /llm configuration."""

    stage: Literal["awaiting_key", "editing_tier"]
    provider: AllowedProvider
    tier: Literal["default", "fast", "coach", "fallbacks"] | None = None


@dataclass(slots=True)
class FeedbackDraft:
    """Ephemeral, single-use ``/feedback`` confirmation snapshot held in RAM."""

    draft_id: str
    telegram_user_id: int
    feedback_text: str
    bundle_bytes: bytes
    filename: str
    buffers_empty: bool
    expires_at: datetime

    @property
    def is_expired(self) -> bool:
        """Return True once the feedback confirmation draft has passed its TTL."""
        return datetime.now(UTC) > self.expires_at


def set_ephemeral_state(
    states: dict[int, Any],
    user_id: int,
    value: Any,
    *,
    ttl: timedelta = EPHEMERAL_STATE_TTL,
) -> None:
    """Store an expiring per-user ephemeral state entry."""
    states[user_id] = (datetime.now(UTC) + ttl, value)


def get_ephemeral_state(states: dict[int, Any], user_id: int) -> Any | None:
    """Return an active ephemeral state value, purging it if expired."""
    entry = states.get(user_id)
    if entry is None:
        return None
    if isinstance(entry, tuple) and len(entry) == 2 and isinstance(entry[0], datetime):
        expires_at, value = entry
        if datetime.now(UTC) > expires_at:
            states.pop(user_id, None)
            return None
        return value
    return entry


def pop_ephemeral_state(states: dict[int, Any], user_id: int) -> Any | None:
    """Pop and return an active ephemeral state value, or None if missing/expired."""
    value = get_ephemeral_state(states, user_id)
    states.pop(user_id, None)
    return value


def _get_onboarding_map(bot_data: dict[str, Any]) -> dict[int, OnboardingState]:
    return bot_data.setdefault(ONBOARDING_STATES_KEY, {})


def peek_onboarding_state(bot_data: dict[str, Any], user_id: int) -> OnboardingState | None:
    """Return the user's OnboardingState without allocating one if absent."""
    states = bot_data.get(ONBOARDING_STATES_KEY)
    if not isinstance(states, dict):
        return None
    state = states.get(user_id)
    return state if isinstance(state, OnboardingState) else None


def get_or_create_onboarding_state(bot_data: dict[str, Any], user_id: int) -> OnboardingState:
    """Return (creating if needed) the user's OnboardingState."""
    return _get_onboarding_map(bot_data).setdefault(user_id, OnboardingState())


def start_onboarding_state(
    bot_data: dict[str, Any],
    user_id: int,
    *,
    mode: Literal["initial", "reconfigure"],
) -> OnboardingState:
    """Initialize or reset a user's OnboardingState into ``awaiting_input`` mode."""
    state = get_or_create_onboarding_state(bot_data, user_id)
    state.stage = "awaiting_input"
    state.mode = mode
    state.language_code = None
    state.language_name = None
    state.iana_timezone = None
    return state


def clear_onboarding_state(bot_data: dict[str, Any], user_id: int) -> None:
    """Remove a user's OnboardingState entry so idle users retain zero memory."""
    states = bot_data.get(ONBOARDING_STATES_KEY)
    if isinstance(states, dict):
        states.pop(user_id, None)


def get_llm_setup_state(bot_data: dict[str, Any], user_id: int) -> LlmSetupState | None:
    """Return the user's active LlmSetupState if present and unexpired."""
    states = bot_data.get(LLM_SETUP_STATES_KEY)
    if not isinstance(states, dict):
        return None
    value = get_ephemeral_state(states, user_id)
    return value if isinstance(value, LlmSetupState) else None


def set_llm_setup_state(
    bot_data: dict[str, Any],
    user_id: int,
    state: LlmSetupState,
) -> None:
    """Persist a TTL-bounded LlmSetupState entry."""
    states: dict[int, Any] = bot_data.setdefault(LLM_SETUP_STATES_KEY, {})
    set_ephemeral_state(states, user_id, state, ttl=LLM_SETUP_STATE_TTL)


def clear_llm_setup_state(bot_data: dict[str, Any], user_id: int) -> None:
    """Remove any pending interactive /llm setup state for a user."""
    states = bot_data.get(LLM_SETUP_STATES_KEY)
    if isinstance(states, dict):
        states.pop(user_id, None)


def has_active_llm_setup_state(bot_data: dict[str, Any], user_id: int) -> bool:
    """Return True if the user currently has an active, unexpired /llm setup state."""
    return get_llm_setup_state(bot_data, user_id) is not None


def clear_conflicting_text_states(
    bot_data: dict[str, Any],
    user_id: int,
    *,
    keep: str | None = None,
) -> None:
    """Drop other pending text-capture states so the active flow owns the next message."""
    for state_key in (
        CUSTOM_PERSONA_STATES_KEY,
        WEEKLY_TIME_STATES_KEY,
        ADMIN_ANNOUNCE_STATES_KEY,
        FEEDBACK_STATES_KEY,
        LLM_SETUP_STATES_KEY,
    ):
        if state_key == keep:
            continue
        state_map = bot_data.get(state_key)
        if isinstance(state_map, dict):
            state_map.pop(user_id, None)


def cancel_active_user_state(bot_data: dict[str, Any], user_id: int) -> list[tuple[str, Any]]:
    """Cancel all active ephemeral text-input flows for a user.

    Returns:
        List of ``(flow_name, payload)`` tuples for every flow that was cancelled.
    """
    cancelled: list[tuple[str, Any]] = []
    custom_states = bot_data.get(CUSTOM_PERSONA_STATES_KEY)
    if isinstance(custom_states, dict) and user_id in custom_states:
        ret = pop_ephemeral_state(custom_states, user_id)
        if ret is not None:
            cancelled.append(("custom_persona", ret))

    announce_states = bot_data.get(ADMIN_ANNOUNCE_STATES_KEY)
    if (
        isinstance(announce_states, dict)
        and user_id in announce_states
        and pop_ephemeral_state(announce_states, user_id) is not None
    ):
        cancelled.append(("admin_announce", True))

    feedback_states = bot_data.get(FEEDBACK_STATES_KEY)
    if (
        isinstance(feedback_states, dict)
        and user_id in feedback_states
        and pop_ephemeral_state(feedback_states, user_id) is not None
    ):
        cancelled.append(("feedback", True))

    time_states = bot_data.get(WEEKLY_TIME_STATES_KEY)
    if isinstance(time_states, dict) and user_id in time_states:
        ret = pop_ephemeral_state(time_states, user_id)
        if ret is not None:
            cancelled.append(("weekly_time", ret))

    barcode_states = bot_data.get(BARCODE_PENDING_KEY)
    if isinstance(barcode_states, dict) and user_id in barcode_states:
        ret = pop_ephemeral_state(barcode_states, user_id)
        if ret is not None:
            cancelled.append(("barcode", ret))

    if has_active_llm_setup_state(bot_data, user_id):
        clear_llm_setup_state(bot_data, user_id)
        cancelled.append(("llm_setup", True))

    return cancelled


def purge_expired_ephemeral_states(bot_data: dict[str, Any]) -> None:
    """Remove expired entries across all TTL-tracked ephemeral state dicts."""
    now = datetime.now(UTC)
    for key in _TTL_TEXT_STATE_KEYS:
        state_map = bot_data.get(key)
        if not isinstance(state_map, dict):
            continue
        expired_keys = [
            uid
            for uid, entry in state_map.items()
            if isinstance(entry, tuple)
            and len(entry) == 2
            and isinstance(entry[0], datetime)
            and now > entry[0]
        ]
        for uid in expired_keys:
            state_map.pop(uid, None)

    drafts_map = bot_data.get(ADMIN_ANNOUNCE_DRAFTS_KEY)
    if isinstance(drafts_map, dict):
        expired_drafts = [
            did for did, draft in drafts_map.items() if getattr(draft, "is_expired", False)
        ]
        for did in expired_drafts:
            drafts_map.pop(did, None)

    fb_drafts = bot_data.get(FEEDBACK_DRAFTS_KEY)
    if isinstance(fb_drafts, dict):
        expired_fb = [
            did for did, draft in fb_drafts.items() if getattr(draft, "is_expired", False)
        ]
        for did in expired_fb:
            fb_drafts.pop(did, None)


def get_in_flight_drafts(bot_data: dict[str, Any]) -> set[int]:
    """Return the shared set of meal draft IDs currently being processed."""
    in_flight = bot_data.get(IN_FLIGHT_DRAFT_IDS_KEY)
    if not isinstance(in_flight, set):
        in_flight = set()
        bot_data[IN_FLIGHT_DRAFT_IDS_KEY] = in_flight
    return in_flight


def finalized_key(user_id: int, action: str, target: str, query: Any) -> tuple[Any, ...] | None:
    """Build an idempotency key for a destructive/finalizing callback action."""
    msg_id = getattr(getattr(query, "message", None), "message_id", None)
    if isinstance(msg_id, int):
        return (user_id, action, target, msg_id)
    return None


def is_already_finalized(bot_data: dict[str, Any], key: tuple[Any, ...] | None) -> bool:
    """Return True if a callback action key was already finalized."""
    if key is None:
        return False
    finalized = bot_data.get(FINALIZED_CALLBACKS_KEY)
    return isinstance(finalized, dict) and key in finalized


def mark_finalized(bot_data: dict[str, Any], key: tuple[Any, ...] | None) -> None:
    """Record a callback action key as finalized under a bounded FIFO cap."""
    if key is None:
        return
    finalized = bot_data.get(FINALIZED_CALLBACKS_KEY)
    if not isinstance(finalized, dict):
        finalized = {}
        bot_data[FINALIZED_CALLBACKS_KEY] = finalized
    finalized[key] = True
    while len(finalized) > _MAX_FINALIZED_CALLBACKS:
        oldest = next(iter(finalized))
        finalized.pop(oldest, None)


def clear_user_runtime_states(bot_data: dict[str, Any] | None, user_id: int) -> None:
    """Remove all in-memory per-user state dicts and owned admin broadcast drafts."""
    if not isinstance(bot_data, dict):
        return
    for state_key in _ALL_PER_USER_STATE_KEYS:
        state_map = bot_data.get(state_key)
        if isinstance(state_map, dict):
            state_map.pop(user_id, None)

    drafts_map = bot_data.get(ADMIN_ANNOUNCE_DRAFTS_KEY)
    if isinstance(drafts_map, dict):
        owned_ids = [
            did for did, d in drafts_map.items() if getattr(d, "admin_user_id", None) == user_id
        ]
        for did in owned_ids:
            drafts_map.pop(did, None)

    fb_drafts = bot_data.get(FEEDBACK_DRAFTS_KEY)
    if isinstance(fb_drafts, dict):
        owned_fb = [
            did for did, d in fb_drafts.items() if getattr(d, "telegram_user_id", None) == user_id
        ]
        for did in owned_fb:
            fb_drafts.pop(did, None)


async def purge_user_runtime_and_external_state(
    *,
    user_id: int,
    db: Database,
    bot: Any,
    bot_data: dict[str, Any] | None,
    revoke_token_fn: Callable[[str], Awaitable[bool]],
    clear_commands: bool = True,
) -> int:
    """Revoke tokens, cancel retry tasks, and clear runtime state.

    Intent:
        Single source of truth for external and in-memory cleanup shared by
        ``/revoke`` and ``/delete_data`` so offboarding paths never drift.

    Constraints:
        - Caller must already hold ``UserLockManager.acquire(user_id)``.
        - Does not delete SQLite rows itself so admin reset vs full delete
          remain explicit at the call site.
    """
    tokens = await db.get_oauth_tokens(user_id)
    if tokens is not None:
        await revoke_token_fn(tokens.refresh_token or tokens.access_token)

    cancelled_tasks = 0
    if isinstance(bot_data, dict):
        retry_queue: RetryQueueService | None = bot_data.get("retry_queue")
        if retry_queue is not None:
            cancelled_tasks = retry_queue.cancel_all_for_user(user_id)
        gh_client = bot_data.get("gh_client")
        discard_fn = getattr(gh_client, "discard_refresh_lock", None)
        if callable(discard_fn):
            discard_fn(user_id)
        diagnostics = bot_data.get("diagnostics")
        clear_diag_fn = getattr(diagnostics, "clear_user", None)
        if callable(clear_diag_fn):
            clear_diag_fn(user_id)

    clear_user_runtime_states(bot_data, user_id)

    if clear_commands and bot is not None and hasattr(bot, "delete_my_commands"):
        try:
            await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=user_id))
        except TelegramError as exc:
            logger.warning(
                "Failed to clear BotCommandScopeChat for offboarded user %s: %s",
                user_id,
                exc,
            )

    return cancelled_tasks
