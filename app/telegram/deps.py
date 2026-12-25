"""Shared Telegram dependency builders, AI execution wrapper, and keyboard helpers."""

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from telegram import InlineKeyboardButton, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.ai.coach import CoachDeps
from app.ai.errors import AIErrorKind, classify_ai_error
from app.ai.personas import PRESET_PERSONAS, CoachBehaviorConfig, CoachPersona
from app.db import Database, UserRecord
from app.google_health.client import GoogleHealthClient
from app.google_health.scoped import ScopedGoogleHealthClient
from app.i18n.service import I18nLike, I18nService, UserI18nView, i18n_for_user
from app.llm_types import UserLLMConfig
from app.observability import ObservabilityHub, bind_user_context
from app.telegram.auth import get_authorized_user
from app.telegram.chunking import resolve_reply_target
from app.telegram.concurrency import get_user_locks
from app.telegram.messaging import reply_text_for_flow, send_message_safe
from app.telegram.progress import ProgressTracker

if TYPE_CHECKING:
    from app.telegram.retry import RetryOperation, RetryQueueService

logger = logging.getLogger(__name__)


def effective_chat_id(update: Update) -> int | None:
    """Return the effective chat ID safely for both real Updates and test stubs."""
    return getattr(getattr(update, "effective_chat", None), "id", None)


async def refresh_user_and_i18n(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
) -> tuple[UserRecord, UserI18nView] | None:
    """Re-fetch user and rebuild i18n view inside a lock so revoked users abort safely."""
    db: Database = context.bot_data["db"]
    user = await db.get_user(user_id)
    if user is None:
        return None
    i18n_service: I18nService = context.bot_data["i18n"]
    return user, i18n_for_user(i18n_service, user)


async def get_authorized_and_i18n(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[UserRecord, UserI18nView] | None:
    """Authorize sender against SQLite and resolve their per-user i18n/timezone view."""
    db: Database = context.bot_data["db"]
    user = await get_authorized_user(update, db)
    if user is None:
        return None
    i18n_service: I18nService = context.bot_data["i18n"]
    view = i18n_for_user(i18n_service, user)
    return user, view


async def get_user_llm_config_or_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    user_i18n: I18nLike,
) -> UserLLMConfig | None:
    """Load the user's BYOK LLM config, or prompt them to run /llm if unconfigured."""
    db: Database = context.bot_data["db"]
    llm_config = await db.get_user_llm_config(user_id)
    if llm_config is None and update.message:
        await update.message.reply_text(user_i18n.msg("llm.not_configured"))
    return llm_config


async def refresh_for_retry(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user: UserRecord,
    i18n: I18nLike,
    llm_config: UserLLMConfig,
    is_retry: bool,
    db: Database | None = None,
) -> tuple[UserRecord, I18nLike, UserLLMConfig] | None:
    """Re-fetch user, locale view, and BYOK LLM config on background retry runs."""
    if not is_retry:
        return user, i18n, llm_config
    user_id = user.telegram_user_id
    ref = await refresh_user_and_i18n(context, user_id)
    if ref is None:
        return None
    active_user, active_i18n = ref
    resolved_db = db if db is not None else context.bot_data["db"]
    active_llm = await resolved_db.get_user_llm_config(user_id)
    if active_llm is None:
        await reply_text_for_flow(
            update, context, active_i18n.msg("llm.not_configured"), is_retry=True
        )
        return None
    return active_user, active_i18n, active_llm


def get_observability_hub(bot_data: dict[str, object] | None) -> ObservabilityHub | None:
    """Return the shared ``ObservabilityHub`` from ``bot_data`` when configured."""
    if not isinstance(bot_data, dict):
        return None
    hub = bot_data.get("observability")
    return hub if isinstance(hub, ObservabilityHub) else None


@asynccontextmanager
async def user_observability_context(
    user_id: int | None,
    context: ContextTypes.DEFAULT_TYPE,
) -> AsyncIterator[None]:
    """Bind ``user_id`` and the shared ``ObservabilityHub`` for non-locked handlers."""
    hub = get_observability_hub(getattr(context, "bot_data", None))
    with bind_user_context(user_id, hub=hub):
        yield


@asynccontextmanager
async def authorized_user_context(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> AsyncIterator[tuple[UserRecord, UserI18nView] | None]:
    """Authorize sender, bind observability context, acquire per-user lock, and re-fetch."""
    auth = await get_authorized_and_i18n(update, context)
    if auth is None:
        yield None
        return
    user, _i18n = auth
    user_id = user.telegram_user_id
    hub = get_observability_hub(getattr(context, "bot_data", None))
    with bind_user_context(user_id, hub=hub):
        async with get_user_locks(context.bot_data).acquire(user_id):
            refreshed = await refresh_user_and_i18n(context, user_id)
            yield refreshed


def scope_gh_client(
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient,
    user_id: int,
    language_code: str,
) -> GoogleHealthClient | ScopedGoogleHealthClient:
    """Bind GoogleHealthClient to a tenant and language when supported."""
    if hasattr(gh_client, "for_user"):
        return gh_client.for_user(user_id, language_code)
    return gh_client


def build_coach_deps(
    context: ContextTypes.DEFAULT_TYPE,
    user: UserRecord,
    llm_config: UserLLMConfig,
    user_i18n: I18nLike,
    *,
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient | None = None,
) -> CoachDeps:
    """Construct CoachDeps bound to the user's tenant, locale, timezone, and Coach style."""
    raw_gh = gh_client if gh_client is not None else context.bot_data["gh_client"]
    return CoachDeps(
        settings=context.bot_data["settings"],
        llm_config=llm_config,
        db=context.bot_data["db"],
        gh_client=scope_gh_client(raw_gh, user.telegram_user_id, user_i18n.language_code),
        telegram_user_id=user.telegram_user_id,
        language=user_i18n.language_code,
        tz=user_i18n.tz,
        coach_config=CoachBehaviorConfig.from_user(user),
    )


def build_persona_keyboard_rows(
    i18n: I18nLike,
    *,
    prefix: str,
    active_persona: CoachPersona | None = None,
) -> list[list[InlineKeyboardButton]]:
    """Build the 3x2 grid of 5 preset Coach personas + Custom button."""

    def _btn(persona: CoachPersona, cb_data: str) -> InlineKeyboardButton:
        base_label = i18n.button(f"persona_{persona.value}")
        label = (
            f"✅ {base_label}"
            if active_persona is not None and active_persona == persona
            else base_label
        )
        return InlineKeyboardButton(label, callback_data=cb_data)

    return [
        [
            _btn(PRESET_PERSONAS[0], f"{prefix}:persona:{PRESET_PERSONAS[0].value}"),
            _btn(PRESET_PERSONAS[1], f"{prefix}:persona:{PRESET_PERSONAS[1].value}"),
        ],
        [
            _btn(PRESET_PERSONAS[2], f"{prefix}:persona:{PRESET_PERSONAS[2].value}"),
            _btn(PRESET_PERSONAS[3], f"{prefix}:persona:{PRESET_PERSONAS[3].value}"),
        ],
        [
            _btn(PRESET_PERSONAS[4], f"{prefix}:persona:{PRESET_PERSONAS[4].value}"),
            _btn(CoachPersona.CUSTOM, f"{prefix}:persona_custom"),
        ],
    ]


async def execute_ai_flow(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_i18n: I18nLike,
    operation: RetryOperation,
    task_label: str,
    error_msg_key: str,
    log_msg: str,
    dedup_key: str | None = None,
    draft_id: int | None = None,
    progress_text: str | None = None,
) -> None:
    """Execute an AI workflow with live progress feedback and retry queueing on transient failures.

    Intent:
        Centralize silent progress bubbles, continuous typing keep-alive, slow
        escalation, and RetryQueueService handoff across all AI-backed flows.

    Constraints:
        - Progress bubbles are always deleted on success or permanent error before
          delivering the final error message, and handed off on transient failures.
    """
    retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")
    bot = getattr(context, "bot", None)
    user_id = update.effective_user.id if update.effective_user else None
    effective_chat = getattr(update, "effective_chat", None)
    chat_id = effective_chat_id(update)
    target_msg = resolve_reply_target(update)
    chat = getattr(target_msg, "chat", None)
    original_msg_id = getattr(update.message, "message_id", None)
    initial_text = progress_text or user_i18n.msg("progress.processing")
    slow_text = user_i18n.msg("progress.still_working")
    started = time.monotonic()
    logger.info("[%s] Processing request (user=%s)", task_label, user_id)
    try:
        async with ProgressTracker(
            bot,
            chat_id,
            initial_text=initial_text,
            slow_text=slow_text,
            reply_to_message_id=original_msg_id,
            chat=chat,
        ) as progress:
            if (
                retry_queue is not None
                and bot is not None
                and update.effective_user
                and effective_chat is not None
            ):
                succeeded = await retry_queue.run_with_retry(
                    operation=operation,
                    bot=bot,
                    job_queue=getattr(context, "job_queue", None),
                    i18n=user_i18n,
                    telegram_user_id=update.effective_user.id,
                    chat_id=effective_chat.id,
                    task_label=task_label,
                    original_message_id=original_msg_id,
                    dedup_key=dedup_key,
                    draft_id=draft_id,
                    progress=progress,
                )
                if succeeded:
                    logger.info(
                        "[%s] Completed in %.1fs (user=%s)",
                        task_label,
                        time.monotonic() - started,
                        user_id,
                    )
            else:
                await operation(False)
                logger.info(
                    "[%s] Completed in %.1fs (user=%s)",
                    task_label,
                    time.monotonic() - started,
                    user_id,
                )
    except Exception as exc:
        logger.exception(log_msg)
        err_key = (
            "llm.invalid_key_runtime"
            if classify_ai_error(exc).kind == AIErrorKind.INVALID_API_KEY
            else error_msg_key
        )
        err_text = user_i18n.msg(err_key)
        if target_msg is not None:
            try:
                await target_msg.reply_text(err_text)
                return
            except TelegramError as reply_exc:
                logger.debug(
                    "Failed to reply with error notice (%s); trying send_message_safe", reply_exc
                )
        if bot is not None and chat_id is not None:
            try:
                await send_message_safe(bot, chat_id=chat_id, text=err_text)
            except TelegramError as send_exc:
                logger.warning("Failed to deliver fallback error notice: %s", send_exc)
