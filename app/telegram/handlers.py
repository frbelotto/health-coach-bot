from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from PIL import Image, UnidentifiedImageError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.ai.analyzer import (
    analyze_new_meal,
    format_meal_coach_context,
    optimize_image_bytes,
    refine_meal,
)
from app.ai.coach import (
    CoachDeps,
    generate_weekly_summary_text,
    run_coach_chat,
)
from app.ai.errors import AIErrorKind, classify_ai_error
from app.ai.models import IntentKind, MealAnalysisResult
from app.ai.personas import MAX_CUSTOM_PERSONA_CHARS, CoachBehaviorConfig
from app.ai.providers import UserLLMConfig
from app.ai.router import classify_intent
from app.barcode import (
    BarcodeLookupStatus,
    build_meal_analysis_from_product,
    decode_barcode_async,
    fetch_openfoodfacts_product,
    format_product_context_for_llm,
)
from app.config import Settings
from app.db import Database, UserRecord
from app.google_health.client import (
    GoogleHealthAPIError,
    GoogleHealthAuthError,
    GoogleHealthClient,
    ScopedGoogleHealthClient,
)
from app.google_health.queries import (
    get_daily_summary,
    get_health_range_summary,
    get_meal_context_bundle,
    get_today_meal_context,
)
from app.i18n.service import I18nService, UserI18nView
from app.oauth_server import build_authorization_url, revoke_google_token
from app.telegram.admin import (
    build_announce_preview_and_keyboard,
    extract_invite_token,
    get_authorized_user,
    handle_invite_redemption,
    is_admin,
)
from app.telegram.announcements import ADMIN_ANNOUNCE_STATES_KEY
from app.telegram.callbacks import (
    CUSTOM_PERSONA_STATES_KEY,
    IN_FLIGHT_DRAFT_IDS_KEY,
    WEEKLY_TIME_STATES_KEY,
    build_coach_style_keyboard,
    build_draft_keyboard,
    get_ephemeral_state,
    pop_ephemeral_state,
    render_profile_message,
)
from app.telegram.concurrency import get_user_locks
from app.telegram.formatters import (
    format_coach_style_menu,
    format_daily_summary,
    format_meal_preview,
)
from app.telegram.messaging import (
    TELEGRAM_MAX_MESSAGE_LENGTH,
    edit_message_safe,
    html_to_plain_text,
    send_message_safe,
    split_telegram_text,
)
from app.telegram.progress import ProgressTracker, keep_typing
from app.telegram.retry_queue import RetryOperation, RetryQueueService

logger = logging.getLogger(__name__)
_MAX_MEDIA_DOWNLOAD_BYTES = 20 * 1024 * 1024


async def _refresh_user_and_i18n(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
) -> tuple[UserRecord, UserI18nView] | None:
    """Re-fetch user and rebuild i18n view inside a lock so revoked users abort safely."""
    db: Database = context.bot_data["db"]
    user = await db.get_user(user_id)
    if user is None:
        return None
    i18n_service: I18nService = context.bot_data["i18n"]
    return user, i18n_service.for_user(
        user.language_code,
        language_name=user.language_name,
        iana_timezone=user.iana_timezone,
    )


def _get_in_flight_drafts(context: ContextTypes.DEFAULT_TYPE) -> set[int]:
    in_flight = context.bot_data.get(IN_FLIGHT_DRAFT_IDS_KEY)
    if not isinstance(in_flight, set):
        in_flight = set()
        context.bot_data[IN_FLIGHT_DRAFT_IDS_KEY] = in_flight
    return in_flight


async def _get_authorized_and_i18n(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[UserRecord, UserI18nView] | None:
    """Authorize sender against SQLite and resolve their per-user i18n/timezone view."""
    db: Database = context.bot_data["db"]
    user = await get_authorized_user(update, db)
    if user is None:
        return None
    i18n_service: I18nService = context.bot_data["i18n"]
    view = i18n_service.for_user(
        user.language_code,
        language_name=user.language_name,
        iana_timezone=user.iana_timezone,
    )
    return user, view


async def _get_user_llm_config_or_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    user_i18n: UserI18nView,
) -> UserLLMConfig | None:
    """Load the user's BYOK LLM config, or prompt them to run /llm if unconfigured."""
    db: Database = context.bot_data["db"]
    llm_config = await db.get_user_llm_config(user_id)
    if llm_config is None and update.message:
        await update.message.reply_text(user_i18n.msg("llm.not_configured"))
    return llm_config


def _scope_gh_client(
    gh_client: GoogleHealthClient,
    user_id: int,
    language_code: str,
) -> GoogleHealthClient | ScopedGoogleHealthClient:
    """Bind GoogleHealthClient to a tenant and language when supported."""
    if hasattr(gh_client, "for_user"):
        return gh_client.for_user(user_id, language_code)
    return gh_client


def _get_deps(
    context: ContextTypes.DEFAULT_TYPE,
    user: UserRecord,
    llm_config: UserLLMConfig,
    user_i18n: UserI18nView,
) -> CoachDeps:
    raw_gh = context.bot_data["gh_client"]
    return CoachDeps(
        settings=context.bot_data["settings"],
        llm_config=llm_config,
        db=context.bot_data["db"],
        gh_client=_scope_gh_client(raw_gh, user.telegram_user_id, user_i18n.language_code),
        telegram_user_id=user.telegram_user_id,
        language=user_i18n.language_code,
        tz=user_i18n.tz,
        coach_config=CoachBehaviorConfig.from_user(user),
    )


def _resolve_reply_target(update: Update) -> Any:
    """Return the Telegram message object for either Message or CallbackQuery updates."""
    if getattr(update, "message", None) is not None:
        return update.message
    query = getattr(update, "callback_query", None)
    if query is not None and getattr(query, "message", None) is not None:
        return query.message
    return None


async def _reply_text_for_flow(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    is_retry: bool,
) -> None:
    """Reply safely with chunking (>4096 chars) and fallback when the reply target is deleted."""
    target_msg = _resolve_reply_target(update)
    bot = getattr(context, "bot", None)
    chat_id = _effective_chat_id(update)
    if is_retry and bot is not None and chat_id is not None:
        await send_message_safe(
            bot,
            chat_id=chat_id,
            text=text,
            reply_to_message_id=getattr(update.message, "message_id", None),
        )
        return
    if target_msg is not None:
        chunks = split_telegram_text(text, TELEGRAM_MAX_MESSAGE_LENGTH)
        try:
            for chunk in chunks:
                await target_msg.reply_text(chunk)
            return
        except BadRequest as exc:
            if bot is not None and chat_id is not None:
                logger.debug("reply_text failed (%s); falling back to send_message_safe", exc)
                await send_message_safe(bot, chat_id=chat_id, text=text)
                return
            raise
    if bot is not None and chat_id is not None:
        await send_message_safe(bot, chat_id=chat_id, text=text)


def _effective_chat_id(update: Update) -> int | None:
    """Return the effective chat ID safely for both real Updates and test stubs."""
    return getattr(getattr(update, "effective_chat", None), "id", None)


async def _execute_ai_flow(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user_i18n: UserI18nView | I18nService,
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
    chat_id = _effective_chat_id(update)
    target_msg = _resolve_reply_target(update)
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


async def build_start_welcome_html(
    db: Database,
    i18n: I18nService | UserI18nView,
    telegram_user_id: int,
) -> str:
    """Build the localized /start welcome HTML message with Google Health connection status."""
    tokens = await db.get_oauth_tokens(telegram_user_id)
    status = i18n.msg("start.status_connected") if tokens else i18n.msg("start.status_disconnected")
    return i18n.msg(
        "start.welcome",
        status=status,
        cmd_barcode=html.escape(i18n.command("barcode")),
        cmd_today=html.escape(i18n.command("today")),
        cmd_summary=html.escape(i18n.command("summary")),
        cmd_profile=html.escape(i18n.command("profile")),
        cmd_llm=html.escape(i18n.command("llm")),
        cmd_auth=html.escape(i18n.command("auth")),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start (including invite deep-links) by showing connection status and commands."""
    if not update.message:
        return
    raw_token = extract_invite_token(context.args)
    if raw_token is not None and await handle_invite_redemption(update, context, raw_token):
        return
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None:
        return
    user, i18n = auth
    db: Database = context.bot_data["db"]
    await update.message.reply_html(await build_start_welcome_html(db, i18n, user.telegram_user_id))


async def cmd_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /auth by gating on privacy consent and sending a 1-tap Google OAuth link."""
    settings: Settings = context.bot_data["settings"]
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message:
        return
    user, i18n = auth
    if user.privacy_accepted_at is None:
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton(i18n.button("privacy_accept"), callback_data="privacy:accept")]]
        )
        await update.message.reply_html(
            i18n.msg("auth.privacy_notice"),
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        return

    db: Database = context.bot_data["db"]
    google_url = await build_authorization_url(settings, db, user.telegram_user_id)

    await update.message.reply_html(
        i18n.msg(
            "auth.instructions",
            google_url=html.escape(google_url),
        ),
        disable_web_page_preview=True,
    )


async def cmd_disconnect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /disconnect by revoking and deleting the user's Google Health OAuth tokens."""
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message:
        return
    user, i18n = auth
    db: Database = context.bot_data["db"]
    async with get_user_locks(context.bot_data).acquire(user.telegram_user_id):
        refreshed = await _refresh_user_and_i18n(context, user.telegram_user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
        tokens = await db.get_oauth_tokens(user.telegram_user_id)
        if tokens is None:
            await update.message.reply_text(i18n.msg("disconnect.not_connected"))
            return

        await revoke_google_token(tokens.refresh_token or tokens.access_token)
        await db.delete_oauth_tokens(user.telegram_user_id)
        await update.message.reply_html(i18n.msg("disconnect.success"))


async def cmd_delete_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /delete_data by prompting for explicit confirmation before purging user data."""
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message:
        return
    user, i18n = auth
    prompt_key = (
        "delete_data.confirm_admin" if user.role == "admin" else "delete_data.confirm_member"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    i18n.button("delete_data_confirm"),
                    callback_data="deldata:confirm",
                ),
                InlineKeyboardButton(
                    i18n.button("delete_data_cancel"),
                    callback_data="deldata:cancel",
                ),
            ]
        ]
    )
    await update.message.reply_html(i18n.msg(prompt_key), reply_markup=keyboard)


async def _build_meal_context(
    context: ContextTypes.DEFAULT_TYPE,
    user: UserRecord,
    i18n: UserI18nView | I18nService,
) -> str | None:
    """Fetch local profile, today's totals, and optional 7-day meal/tip memory non-blockingly."""
    db: Database = context.bot_data["db"]
    raw_gh: GoogleHealthClient | None = context.bot_data.get("gh_client")
    gh_client = (
        _scope_gh_client(raw_gh, user.telegram_user_id, i18n.language_code)
        if raw_gh is not None
        else None
    )
    profile = await db.get_user_profile(user.telegram_user_id)
    include_history = bool(user.coach_history_feedback_enabled)
    target_date = datetime.now(i18n.tz).date()
    if gh_client is None:
        today_summary, recent_7d_nutrition = None, None
    elif include_history:
        today_summary, recent_7d_nutrition = await get_meal_context_bundle(
            gh_client,
            target_date=target_date,
            tz=i18n.tz,
            include_7d_history=True,
        )
    else:
        today_summary = await get_today_meal_context(
            gh_client,
            target_date=target_date,
            tz=i18n.tz,
        )
        recent_7d_nutrition = None
    recent_tips = (
        await db.get_recent_coach_tips(user.telegram_user_id, limit=5, within_days=7)
        if include_history
        else None
    )
    return (
        format_meal_coach_context(
            profile,
            today_summary,
            recent_7d_nutrition=recent_7d_nutrition,
            recent_tips=recent_tips,
        )
        or None
    )


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /today by fetching today's Google Health summary and formatting it deterministically."""
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message:
        return
    user, i18n = auth
    gh_client = _scope_gh_client(
        context.bot_data["gh_client"], user.telegram_user_id, i18n.language_code
    )
    today = datetime.now(i18n.tz).date()
    bot = getattr(context, "bot", None)
    chat_id = _effective_chat_id(update)
    try:
        async with keep_typing(bot, chat_id, chat=update.message.chat):
            summary = await get_daily_summary(gh_client, target_date=today, tz=i18n.tz)
    except GoogleHealthAuthError as exc:
        await update.message.reply_text(f"🔐 {i18n.msg(f'auth_errors.{exc.error_key}')}")
        return
    except GoogleHealthAPIError, Exception:
        logger.exception("Error fetching /today Google Health data")
        await update.message.reply_text(i18n.msg("today.error"))
        return

    await _reply_html_safe(update.message, format_daily_summary(summary, i18n=i18n))


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /summary by pre-fetching 7-day Google Health data and running a single Coach request."""
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.effective_user:
        return
    user, i18n = auth
    user_id = user.telegram_user_id
    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await _refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
        db: Database = context.bot_data["db"]
        llm_config = await _get_user_llm_config_or_prompt(update, context, user_id, i18n)
        if llm_config is None:
            return

        async def _run_summary(is_retry: bool) -> None:
            active_user, active_i18n, active_llm = user, i18n, llm_config
            if is_retry:
                ref = await _refresh_user_and_i18n(context, user_id)
                if ref is None:
                    return
                active_user, active_i18n = ref
                active_llm = await db.get_user_llm_config(user_id)
                if active_llm is None:
                    await _reply_text_for_flow(
                        update, context, active_i18n.msg("llm.not_configured"), is_retry=True
                    )
                    return
            gh_client = _scope_gh_client(
                context.bot_data["gh_client"], user_id, active_i18n.language_code
            )
            deps = _get_deps(context, active_user, active_llm, active_i18n)
            end_d = datetime.now(active_i18n.tz).date()
            start_d = end_d - timedelta(days=6)
            try:
                weekly_summary = await get_health_range_summary(
                    gh_client,
                    start_date=start_d,
                    end_date=end_d,
                    tz=active_i18n.tz,
                    include_meal_details=False,
                    include_body_lookback=True,
                )
            except GoogleHealthAuthError as exc:
                await _reply_text_for_flow(
                    update,
                    context,
                    f"🔐 {active_i18n.msg(f'auth_errors.{exc.error_key}')}",
                    is_retry=is_retry,
                )
                return
            text = await generate_weekly_summary_text(deps, preloaded_summary=weekly_summary)
            await _reply_text_for_flow(update, context, text, is_retry=is_retry)

        await _execute_ai_flow(
            update,
            context,
            user_i18n=i18n,
            operation=_run_summary,
            task_label="cmd_summary",
            error_msg_key="summary.error",
            log_msg="Error generating weekly summary",
            dedup_key="cmd_summary",
        )


async def cmd_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /profile deterministically to display/clear the user's personal profile and account settings."""
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.effective_user:
        return
    user, i18n = auth
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    user_id = user.telegram_user_id

    for state_key in (
        CUSTOM_PERSONA_STATES_KEY,
        ADMIN_ANNOUNCE_STATES_KEY,
        WEEKLY_TIME_STATES_KEY,
        "llm_setup_states",
    ):
        state_map = context.bot_data.get(state_key)
        if isinstance(state_map, dict):
            state_map.pop(user_id, None)

    if context.args and context.args[0].lower() in ("clear", "reset"):
        async with get_user_locks(context.bot_data).acquire(user_id):
            await db.upsert_user_profile(
                user_id,
                goal="",
                dietary_preferences="",
                restrictions="",
                notes="",
                routine_and_training="",
                active_plan="",
            )
        await update.message.reply_text(i18n.msg("profile.cleared"))
        return

    text, keyboard = await render_profile_message(db, settings, user, i18n)
    await _reply_html_safe(update.message, text, reply_markup=keyboard)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel any active ephemeral text-input setup flow (custom persona, weekly time, or /announce)."""
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message:
        return
    user, i18n = auth
    uid = user.telegram_user_id

    async with get_user_locks(context.bot_data).acquire(uid):
        refreshed = await _refresh_user_and_i18n(context, uid)
        if refreshed is None:
            return
        user, i18n = refreshed
        cancelled_any = False
        custom_states: dict[int, Any] = context.bot_data.get(CUSTOM_PERSONA_STATES_KEY, {})
        if uid in custom_states:
            return_to = pop_ephemeral_state(custom_states, uid)
            if return_to is not None:
                await update.message.reply_text(i18n.msg("coach_style.custom_cancelled"))
                if return_to == "onboarding":
                    db: Database = context.bot_data["db"]
                    await _reply_html_safe(
                        update.message, await build_start_welcome_html(db, i18n, uid)
                    )
                cancelled_any = True

        announce_states: dict[int, bool] = context.bot_data.get(ADMIN_ANNOUNCE_STATES_KEY, {})
        if uid in announce_states:
            announce_states.pop(uid, None)
            await update.message.reply_text("❌ Admin broadcast input cancelled.")
            cancelled_any = True

        time_states: dict[int, Any] = context.bot_data.get(WEEKLY_TIME_STATES_KEY, {})
        if uid in time_states:
            if pop_ephemeral_state(time_states, uid) is not None:
                await update.message.reply_text(i18n.msg("profile.weekly_time_cancelled"))
                cancelled_any = True

        if _pop_active_barcode_pending(context, uid) is not None:
            await update.message.reply_text("❌ Barcode scan cancelled.")
            cancelled_any = True

        if not cancelled_any:
            await update.message.reply_text(i18n.msg("cancel.nothing_active"))


_BARCODE_CAPTION_RE = re.compile(r"^/barcode(?:@\w+)?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_BARCODE_PENDING_TTL = timedelta(minutes=5)


def _extract_barcode_caption(caption: str | None) -> tuple[bool, str]:
    """Return (is_barcode_command, trailing_consumption_text) for photo/document captions."""
    if not caption:
        return False, ""
    match = _BARCODE_CAPTION_RE.match(caption.strip())
    if not match:
        return False, caption.strip()
    return True, (match.group(1) or "").strip()


def _pop_active_barcode_pending(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> str | None:
    """Pop and return pending /barcode consumption text if it has not expired."""
    pending: dict[int, tuple[datetime, str]] = context.bot_data.setdefault("barcode_pending", {})
    entry = pending.pop(user_id, None)
    if not entry:
        return None
    expires_at, consumption_text = entry
    if datetime.now(UTC) > expires_at:
        return None
    return consumption_text


async def cmd_barcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /barcode by placing the user in a short-lived awaiting-photo state."""
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.effective_user:
        return
    _, i18n = auth
    consumption_text = " ".join(context.args).strip() if context.args else ""
    async with get_user_locks(context.bot_data).acquire(update.effective_user.id):
        pending: dict[int, tuple[datetime, str]] = context.bot_data.setdefault(
            "barcode_pending", {}
        )
        pending[update.effective_user.id] = (
            datetime.now(UTC) + _BARCODE_PENDING_TTL,
            consumption_text,
        )
    await update.message.reply_text(i18n.msg("barcode.awaiting_photo"))


def _html_to_plain_text(html_text: str) -> str:
    """Convert Telegram HTML into readable plain text while preserving link URLs."""
    return html_to_plain_text(html_text)


async def _reply_html_safe(message: Any, html_text: str, **kwargs: Any) -> Any:
    """Send an HTML reply, chunking oversized content and falling back to plain text."""
    if len(html_text) > TELEGRAM_MAX_MESSAGE_LENGTH:
        plain = html_to_plain_text(html_text)
        last_sent = None
        chunks = split_telegram_text(plain, TELEGRAM_MAX_MESSAGE_LENGTH)
        for idx, chunk in enumerate(chunks):
            chunk_kwargs = dict(kwargs) if idx == len(chunks) - 1 else {}
            last_sent = await message.reply_text(chunk, **chunk_kwargs)
        return last_sent
    try:
        return await message.reply_html(html_text, **kwargs)
    except BadRequest as exc:
        logger.warning("Telegram rejected HTML reply (%s); falling back to plain text.", exc)
        return await message.reply_text(_html_to_plain_text(html_text), **kwargs)


def _build_html_link(url: str, label: str) -> str:
    """Build an escaped Telegram HTML anchor tag without exposing markup to translation."""
    return f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>'


async def _process_barcode_photo(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    user: UserRecord,
    i18n: UserI18nView | I18nService,
    raw_bytes: bytes,
    consumption_text: str,
) -> None:
    """Decode barcode locally, query Open Food Facts, and open a meal draft or contribution hint."""
    assert update.message
    bot = getattr(context, "bot", None)
    chat_id = _effective_chat_id(update)
    async with keep_typing(bot, chat_id, chat=update.message.chat):
        barcode = await decode_barcode_async(raw_bytes)
        if not barcode:
            await update.message.reply_text(i18n.msg("barcode.decode_failed"))
            return

        lookup = await fetch_openfoodfacts_product(
            barcode,
            user_agent=settings.openfoodfacts_user_agent,
            language=i18n.language_code,
            fallback_product_name=i18n.msg("barcode.unknown_product", barcode=barcode),
        )
    if lookup.status == BarcodeLookupStatus.NOT_FOUND:
        await _reply_html_safe(
            update.message,
            i18n.msg(
                "barcode.not_found",
                barcode=html.escape(barcode),
                product_link=_build_html_link(
                    lookup.product_url,
                    i18n.msg("barcode.link_open_product"),
                ),
                contribute_link=_build_html_link(
                    lookup.contribute_url,
                    i18n.msg("barcode.link_how_to_contribute"),
                ),
            ),
            disable_web_page_preview=True,
        )
        return

    if lookup.status == BarcodeLookupStatus.INCOMPLETE_NUTRITION:
        await _reply_html_safe(
            update.message,
            i18n.msg(
                "barcode.incomplete_nutrition",
                barcode=html.escape(barcode),
                product_name=html.escape(lookup.product_name or barcode),
                product_link=_build_html_link(
                    lookup.product_url,
                    i18n.msg("barcode.link_edit_product"),
                ),
                contribute_link=_build_html_link(
                    lookup.contribute_url,
                    i18n.msg("barcode.link_how_to_contribute"),
                ),
            ),
            disable_web_page_preview=True,
        )
        return

    if lookup.status != BarcodeLookupStatus.FOUND or not lookup.product:
        await update.message.reply_text(i18n.msg("barcode.api_error"))
        return

    now_local = datetime.now(i18n.tz)
    if consumption_text.strip():
        assert update.effective_user
        product_context = format_product_context_for_llm(lookup.product, consumption_text)
        user_id = update.effective_user.id
        llm_config = await _get_user_llm_config_or_prompt(update, context, user_id, i18n)
        if llm_config is None:
            return

        async def _run_barcode_scaling(is_retry: bool) -> None:
            active_user, active_i18n, active_llm = user, i18n, llm_config
            if is_retry:
                ref = await _refresh_user_and_i18n(context, user_id)
                if ref is None:
                    return
                active_user, active_i18n = ref
                active_llm = await db.get_user_llm_config(user_id)
                if active_llm is None:
                    await _reply_text_for_flow(
                        update, context, active_i18n.msg("llm.not_configured"), is_retry=True
                    )
                    return
            active_coach = CoachBehaviorConfig.from_user(active_user)
            meal_context = await _build_meal_context(context, active_user, active_i18n)
            analysis, history_json = await analyze_new_meal(
                active_llm,
                now_local=now_local,
                caption_or_text=product_context,
                image_bytes=None,
                language=active_i18n.language_code,
                iana_timezone=active_i18n.iana_timezone,
                user_profile_context=meal_context,
                coach_config=active_coach,
            )
            await _send_new_draft_preview(
                update=update,
                context=context,
                settings=settings,
                db=db,
                i18n=active_i18n,
                analysis=analysis,
                history_json=history_json,
                media_paths=[],
                show_life_impact=active_coach.life_impact_enabled,
                is_retry=is_retry,
            )

        await _execute_ai_flow(
            update,
            context,
            user_i18n=i18n,
            operation=_run_barcode_scaling,
            task_label="barcode_scaling",
            error_msg_key="errors.process_text",
            log_msg=f"Error scaling barcode product {barcode} with consumption note",
        )
        return

    analysis = build_meal_analysis_from_product(lookup.product, now_local=now_local, i18n=i18n)
    await _send_new_draft_preview(
        update=update,
        context=context,
        settings=settings,
        db=db,
        i18n=i18n,
        analysis=analysis,
        history_json="",
        media_paths=[],
    )


async def _send_new_draft_preview(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    i18n: UserI18nView | I18nService,
    analysis: MealAnalysisResult,
    history_json: str,
    media_paths: list[str],
    show_life_impact: bool = False,
    is_retry: bool = False,
) -> None:
    assert update.message and update.effective_user and update.effective_chat
    granularity = analysis.recommended_granularity
    draft = await db.create_meal_draft(
        telegram_user_id=update.effective_user.id,
        chat_id=update.effective_chat.id,
        granularity_mode=granularity,
        draft_json=analysis.model_dump_json(),
        message_history_json=history_json,
        media_paths=media_paths,
        ttl_minutes=settings.draft_ttl_minutes,
        expire_previous=not is_retry,
    )
    preview_text = format_meal_preview(
        analysis,
        granularity_mode=granularity,
        tz=i18n.tz,
        i18n=i18n,
        show_life_impact=show_life_impact,
    )
    keyboard = build_draft_keyboard(draft.id, granularity, len(analysis.items) > 1, i18n)
    bot = getattr(context, "bot", None)
    if is_retry and bot is not None:
        sent = await send_message_safe(
            bot,
            chat_id=update.effective_chat.id,
            text=preview_text,
            parse_mode="HTML",
            reply_to_message_id=getattr(update.message, "message_id", None),
            reply_markup=keyboard,
        )
    else:
        try:
            sent = await _reply_html_safe(update.message, preview_text, reply_markup=keyboard)
        except BadRequest as exc:
            if bot is not None:
                logger.debug("reply_html failed for draft preview (%s); sending directly", exc)
                sent = await send_message_safe(
                    bot,
                    chat_id=update.effective_chat.id,
                    text=preview_text,
                    parse_mode="HTML",
                    reply_markup=keyboard,
                )
            else:
                raise
    if sent and getattr(sent, "message_id", None) is not None:
        await db.update_meal_draft(draft.id, preview_message_id=sent.message_id)


async def _refine_existing_draft(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    llm_config: UserLLMConfig,
    db: Database,
    user: UserRecord,
    i18n: UserI18nView | I18nService,
    draft_id: int,
    refinement_text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    now_local: datetime | None = None,
    is_retry: bool = False,
) -> str | None:
    assert update.message and update.effective_chat and update.effective_user
    in_flight = _get_in_flight_drafts(context)
    in_flight.add(draft_id)
    try:
        if is_retry:
            ref = await _refresh_user_and_i18n(context, user.telegram_user_id)
            if ref is None:
                return "draft_inactive"
            user, i18n = ref
            fresh_llm = await db.get_user_llm_config(user.telegram_user_id)
            if fresh_llm is None:
                await _reply_text_for_flow(
                    update, context, i18n.msg("llm.not_configured"), is_retry=True
                )
                return "draft_inactive"
            llm_config = fresh_llm

        draft = await db.get_meal_draft(draft_id)
        if not draft or draft.status != "active":
            return "draft_inactive"

        coach_cfg = CoachBehaviorConfig.from_user(user)
        current = MealAnalysisResult.model_validate_json(draft.draft_json)
        meal_context = await _build_meal_context(context, user, i18n)
        updated, updated_history_json = await refine_meal(
            llm_config,
            now_local=now_local or datetime.now(i18n.tz),
            previous_history_json=draft.message_history_json,
            current_draft=current,
            refinement_text=refinement_text,
            audio_bytes=audio_bytes,
            audio_media_type=audio_media_type,
            language=i18n.language_code,
            iana_timezone=i18n.iana_timezone,
            user_profile_context=meal_context,
            coach_config=coach_cfg,
        )
        await db.update_meal_draft(
            draft.id,
            draft_json=updated.model_dump_json(),
            message_history_json=updated_history_json,
            ttl_minutes=settings.draft_ttl_minutes,
        )

        preview_text = format_meal_preview(
            updated,
            granularity_mode=draft.granularity_mode,
            tz=i18n.tz,
            i18n=i18n,
            show_life_impact=coach_cfg.life_impact_enabled,
        )
        keyboard = build_draft_keyboard(
            draft.id, draft.granularity_mode, len(updated.items) > 1, i18n
        )
        bot = getattr(context, "bot", None)

        if draft.preview_message_id and bot is not None:
            edited = await edit_message_safe(
                bot,
                chat_id=draft.chat_id,
                message_id=draft.preview_message_id,
                text=preview_text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            if edited:
                await _reply_text_for_flow(
                    update, context, i18n.msg("meal.preview_updated"), is_retry=is_retry
                )
                return None

        if is_retry and bot is not None:
            sent = await send_message_safe(
                bot,
                chat_id=update.effective_chat.id,
                text=preview_text,
                parse_mode="HTML",
                reply_to_message_id=getattr(update.message, "message_id", None),
                reply_markup=keyboard,
            )
        else:
            try:
                sent = await _reply_html_safe(update.message, preview_text, reply_markup=keyboard)
            except BadRequest as exc:
                if bot is not None:
                    logger.debug("reply_html failed for refined draft (%s); sending directly", exc)
                    sent = await send_message_safe(
                        bot,
                        chat_id=update.effective_chat.id,
                        text=preview_text,
                        parse_mode="HTML",
                        reply_markup=keyboard,
                    )
                else:
                    raise
        if sent and getattr(sent, "message_id", None) is not None:
            await db.update_meal_draft(draft.id, preview_message_id=sent.message_id)
        return None
    finally:
        in_flight.discard(draft_id)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle meal photos by optimizing the image in memory and creating a draft."""
    settings: Settings = context.bot_data["settings"]
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.message.photo or not update.effective_user:
        return
    user, i18n = auth
    db: Database = context.bot_data["db"]
    bot = getattr(context, "bot", None)
    chat_id = _effective_chat_id(update)
    user_id = update.effective_user.id
    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await _refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
        photo = update.message.photo[-1]
        photo_size = getattr(photo, "file_size", None)
        if isinstance(photo_size, int) and photo_size > _MAX_MEDIA_DOWNLOAD_BYTES:
            await update.message.reply_text(i18n.msg("errors.media_too_large"))
            return
        try:
            async with keep_typing(bot, chat_id, chat=update.message.chat):
                tg_file = await photo.get_file()
                raw_bytes = bytes(await tg_file.download_as_bytearray())
        except TelegramError as exc:
            logger.warning("Failed to download Telegram photo for user=%s: %s", user_id, exc)
            await update.message.reply_text(i18n.msg("errors.analyze_photo"))
            return

        is_barcode_cmd, caption_text = _extract_barcode_caption(update.message.caption)
        pending_text = _pop_active_barcode_pending(context, user_id)
        if is_barcode_cmd or pending_text is not None:
            combined_consumption = " ".join(
                part for part in (pending_text, caption_text) if part
            ).strip()
            await _process_barcode_photo(
                update=update,
                context=context,
                settings=settings,
                db=db,
                user=user,
                i18n=i18n,
                raw_bytes=raw_bytes,
                consumption_text=combined_consumption,
            )
            return

        try:
            optimized = await asyncio.to_thread(optimize_image_bytes, raw_bytes)
        except UnidentifiedImageError, OSError, Image.DecompressionBombError:
            logger.warning("Invalid or unreadable meal photo uploaded by user=%s", user_id)
            await update.message.reply_text(i18n.msg("errors.invalid_image"))
            return
        now_local = datetime.now(i18n.tz)
        caption = update.message.caption
        llm_config = await _get_user_llm_config_or_prompt(update, context, user_id, i18n)
        if llm_config is None:
            return

        async def _run_photo(is_retry: bool) -> None:
            active_user, active_i18n, active_llm = user, i18n, llm_config
            if is_retry:
                ref = await _refresh_user_and_i18n(context, user_id)
                if ref is None:
                    return
                active_user, active_i18n = ref
                active_llm = await db.get_user_llm_config(user_id)
                if active_llm is None:
                    await _reply_text_for_flow(
                        update, context, active_i18n.msg("llm.not_configured"), is_retry=True
                    )
                    return
            active_coach = CoachBehaviorConfig.from_user(active_user)
            meal_context = await _build_meal_context(context, active_user, active_i18n)
            analysis, history_json = await analyze_new_meal(
                active_llm,
                now_local=now_local,
                caption_or_text=caption,
                image_bytes=optimized,
                language=active_i18n.language_code,
                iana_timezone=active_i18n.iana_timezone,
                user_profile_context=meal_context,
                coach_config=active_coach,
            )
            await _send_new_draft_preview(
                update=update,
                context=context,
                settings=settings,
                db=db,
                i18n=active_i18n,
                analysis=analysis,
                history_json=history_json,
                media_paths=[],
                show_life_impact=active_coach.life_impact_enabled,
                is_retry=is_retry,
            )

        await _execute_ai_flow(
            update,
            context,
            user_i18n=i18n,
            operation=_run_photo,
            task_label="photo_meal",
            error_msg_key="errors.analyze_photo",
            log_msg="Error analyzing meal photo",
        )


async def handle_image_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle uncompressed image documents when sent for /barcode scanning."""
    settings: Settings = context.bot_data["settings"]
    auth = await _get_authorized_and_i18n(update, context)
    if (
        auth is None
        or not update.message
        or not update.message.document
        or not update.effective_user
    ):
        return
    user, i18n = auth
    user_id = update.effective_user.id
    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await _refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
        is_barcode_cmd, caption_text = _extract_barcode_caption(update.message.caption)
        pending_text = _pop_active_barcode_pending(context, user_id)
        if not is_barcode_cmd and pending_text is None:
            return

        doc_size = getattr(update.message.document, "file_size", None)
        if isinstance(doc_size, int) and doc_size > _MAX_MEDIA_DOWNLOAD_BYTES:
            await update.message.reply_text(i18n.msg("errors.media_too_large"))
            return

        db: Database = context.bot_data["db"]
        bot = getattr(context, "bot", None)
        chat_id = _effective_chat_id(update)
        try:
            async with keep_typing(bot, chat_id, chat=update.message.chat):
                tg_file = await update.message.document.get_file()
                raw_bytes = bytes(await tg_file.download_as_bytearray())
        except TelegramError as exc:
            logger.warning("Failed to download image document for user=%s: %s", user_id, exc)
            await update.message.reply_text(i18n.msg("errors.invalid_image"))
            return
        combined_consumption = " ".join(
            part for part in (pending_text, caption_text) if part
        ).strip()
        await _process_barcode_photo(
            update=update,
            context=context,
            settings=settings,
            db=db,
            user=user,
            i18n=i18n,
            raw_bytes=raw_bytes,
            consumption_text=combined_consumption,
        )


async def handle_voice_or_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle voice/audio messages by refining an active draft, logging a meal, or chatting with the Coach."""
    settings: Settings = context.bot_data["settings"]
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.effective_user:
        return
    user, i18n = auth

    voice = update.message.voice or update.message.audio
    if not voice:
        return

    db: Database = context.bot_data["db"]
    user_id = update.effective_user.id
    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await _refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
        llm_config = await _get_user_llm_config_or_prompt(update, context, user_id, i18n)
        if llm_config is None:
            return
        voice_size = getattr(voice, "file_size", None)
        if isinstance(voice_size, int) and voice_size > _MAX_MEDIA_DOWNLOAD_BYTES:
            await update.message.reply_text(i18n.msg("errors.media_too_large"))
            return
        bot = getattr(context, "bot", None)
        chat_id = _effective_chat_id(update)
        try:
            async with keep_typing(bot, chat_id, chat=update.message.chat):
                tg_file = await voice.get_file()
                audio_bytes = bytes(await tg_file.download_as_bytearray())
        except TelegramError as exc:
            logger.warning("Failed to download Telegram audio for user=%s: %s", user_id, exc)
            await update.message.reply_text(i18n.msg("errors.process_audio"))
            return
        media_type = voice.mime_type or "audio/ogg"
        now_local = datetime.now(i18n.tz)

        active_draft = await db.get_active_meal_draft(user_id)
        if active_draft:
            await _execute_ai_flow(
                update,
                context,
                user_i18n=i18n,
                operation=lambda is_retry: _refine_existing_draft(
                    update=update,
                    context=context,
                    settings=settings,
                    llm_config=llm_config,
                    db=db,
                    user=user,
                    i18n=i18n,
                    draft_id=active_draft.id,
                    audio_bytes=audio_bytes,
                    audio_media_type=media_type,
                    now_local=now_local,
                    is_retry=is_retry,
                ),
                task_label="refine_audio",
                error_msg_key="errors.refine_draft",
                log_msg="Error refining draft via audio",
                draft_id=active_draft.id,
            )
            return

        resolved_intent: IntentKind | None = None

        async def _run_audio(is_retry: bool) -> None:
            nonlocal resolved_intent
            active_user, active_i18n, active_llm = user, i18n, llm_config
            if is_retry:
                ref = await _refresh_user_and_i18n(context, user_id)
                if ref is None:
                    return
                active_user, active_i18n = ref
                active_llm = await db.get_user_llm_config(user_id)
                if active_llm is None:
                    await _reply_text_for_flow(
                        update, context, active_i18n.msg("llm.not_configured"), is_retry=True
                    )
                    return
            active_coach = CoachBehaviorConfig.from_user(active_user)
            if resolved_intent is None:
                resolved_intent = (
                    await classify_intent(
                        active_llm, audio_bytes=audio_bytes, audio_media_type=media_type
                    )
                ).intent
                logger.info(
                    "[audio_message] Routed intent=%s (user=%s)",
                    resolved_intent,
                    user_id,
                )
            if resolved_intent == IntentKind.LOG_ENTRY:
                meal_context = await _build_meal_context(context, active_user, active_i18n)
                analysis, history_json = await analyze_new_meal(
                    active_llm,
                    now_local=now_local,
                    audio_bytes=audio_bytes,
                    audio_media_type=media_type,
                    language=active_i18n.language_code,
                    iana_timezone=active_i18n.iana_timezone,
                    user_profile_context=meal_context,
                    coach_config=active_coach,
                )
                await _send_new_draft_preview(
                    update=update,
                    context=context,
                    settings=settings,
                    db=db,
                    i18n=active_i18n,
                    analysis=analysis,
                    history_json=history_json,
                    media_paths=[],
                    show_life_impact=active_coach.life_impact_enabled,
                    is_retry=is_retry,
                )
                return

            deps = _get_deps(context, active_user, active_llm, active_i18n)
            reply = await run_coach_chat(deps, audio_bytes=audio_bytes, audio_media_type=media_type)
            await _reply_text_for_flow(update, context, reply, is_retry=is_retry)

        await _execute_ai_flow(
            update,
            context,
            user_i18n=i18n,
            operation=_run_audio,
            task_label="audio_message",
            error_msg_key="errors.process_audio",
            log_msg="Error processing voice/audio message",
        )


_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle free-form text messages by refining an active draft, logging a meal, or chatting with the Coach."""
    settings: Settings = context.bot_data["settings"]
    auth = await _get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.message.text or not update.effective_user:
        return
    user, i18n = auth

    text = update.message.text.strip()
    if not text:
        return

    user_id = update.effective_user.id

    from app.telegram.llm_setup import handle_llm_text_input

    if await handle_llm_text_input(update, context):
        return

    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await _refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        user, i18n = refreshed

        db: Database = context.bot_data["db"]

        announce_states: dict[int, bool] = context.bot_data.get(ADMIN_ANNOUNCE_STATES_KEY, {})
        if user_id in announce_states and is_admin(user, settings):
            announce_states.pop(user_id, None)
            preview_html, keyboard = await build_announce_preview_and_keyboard(
                context=context,
                db=db,
                admin_user_id=user_id,
                raw_text=text,
            )
            await _reply_html_safe(update.message, preview_html, reply_markup=keyboard)
            return

        custom_states: dict[int, Any] = context.bot_data.get(CUSTOM_PERSONA_STATES_KEY, {})
        custom_return_to = get_ephemeral_state(custom_states, user_id)
        if custom_return_to is not None:
            if len(text) > MAX_CUSTOM_PERSONA_CHARS:
                await _reply_html_safe(
                    update.message,
                    i18n.msg(
                        "coach_style.custom_too_long",
                        length=len(text),
                        max_len=MAX_CUSTOM_PERSONA_CHARS,
                    ),
                )
                return
            pop_ephemeral_state(custom_states, user_id)
            updated_user = await db.update_user_coach_settings(
                user_id,
                persona="custom",
                custom_prompt=text,
            )
            await db.clear_coach_messages(user_id)
            if custom_return_to == "onboarding":
                await _reply_html_safe(update.message, i18n.msg("coach_style.custom_saved"))
                await _reply_html_safe(
                    update.message, await build_start_welcome_html(db, i18n, user_id)
                )
            else:
                await _reply_html_safe(
                    update.message,
                    format_coach_style_menu(updated_user, i18n=i18n, switched=True),
                    reply_markup=build_coach_style_keyboard(updated_user, i18n=i18n),
                )
            return

        time_states: dict[int, Any] = context.bot_data.get(WEEKLY_TIME_STATES_KEY, {})
        day_idx = get_ephemeral_state(time_states, user_id)
        if day_idx is not None:
            match = _HHMM_RE.match(text)
            if not match:
                await _reply_html_safe(update.message, i18n.msg("profile.weekly_invalid_time"))
                return
            hour_val, min_val = int(match.group(1)), int(match.group(2))
            if not (0 <= hour_val <= 23 and 0 <= min_val <= 59):
                await _reply_html_safe(update.message, i18n.msg("profile.weekly_invalid_time"))
                return
            pop_ephemeral_state(time_states, user_id)
            updated_user = await db.update_user_weekly_summary(
                user_id,
                enabled=True,
                day_of_week=day_idx,
                hour=hour_val,
                minute=min_val,
            )
            prof_text, prof_kb = await render_profile_message(db, settings, updated_user, i18n)
            await _reply_html_safe(update.message, prof_text, reply_markup=prof_kb)
            return

        now_local = datetime.now(i18n.tz)
        llm_config = await _get_user_llm_config_or_prompt(update, context, user_id, i18n)
        if llm_config is None:
            return

        active_draft = await db.get_active_meal_draft(user_id)
        if active_draft:
            await _execute_ai_flow(
                update,
                context,
                user_i18n=i18n,
                operation=lambda is_retry: _refine_existing_draft(
                    update=update,
                    context=context,
                    settings=settings,
                    llm_config=llm_config,
                    db=db,
                    user=user,
                    i18n=i18n,
                    draft_id=active_draft.id,
                    refinement_text=text,
                    now_local=now_local,
                    is_retry=is_retry,
                ),
                task_label="refine_text",
                error_msg_key="errors.refine_draft",
                log_msg="Error refining draft via text",
                draft_id=active_draft.id,
            )
            return

        resolved_intent: IntentKind | None = None

        async def _run_text(is_retry: bool) -> None:
            nonlocal resolved_intent
            active_user, active_i18n, active_llm = user, i18n, llm_config
            if is_retry:
                ref = await _refresh_user_and_i18n(context, user_id)
                if ref is None:
                    return
                active_user, active_i18n = ref
                active_llm = await db.get_user_llm_config(user_id)
                if active_llm is None:
                    await _reply_text_for_flow(
                        update, context, active_i18n.msg("llm.not_configured"), is_retry=True
                    )
                    return
            active_coach = CoachBehaviorConfig.from_user(active_user)
            if resolved_intent is None:
                resolved_intent = (await classify_intent(active_llm, text=text)).intent
                logger.info(
                    "[text_message] Routed intent=%s (user=%s)",
                    resolved_intent,
                    user_id,
                )
            if resolved_intent == IntentKind.LOG_ENTRY:
                meal_context = await _build_meal_context(context, active_user, active_i18n)
                analysis, history_json = await analyze_new_meal(
                    active_llm,
                    now_local=now_local,
                    caption_or_text=text,
                    language=active_i18n.language_code,
                    iana_timezone=active_i18n.iana_timezone,
                    user_profile_context=meal_context,
                    coach_config=active_coach,
                )
                await _send_new_draft_preview(
                    update=update,
                    context=context,
                    settings=settings,
                    db=db,
                    i18n=active_i18n,
                    analysis=analysis,
                    history_json=history_json,
                    media_paths=[],
                    show_life_impact=active_coach.life_impact_enabled,
                    is_retry=is_retry,
                )
                return

            deps = _get_deps(context, active_user, active_llm, active_i18n)
            reply = await run_coach_chat(deps, text=text)
            await _reply_text_for_flow(update, context, reply, is_retry=is_retry)

        await _execute_ai_flow(
            update,
            context,
            user_i18n=i18n,
            operation=_run_text,
            task_label="text_message",
            error_msg_key="errors.process_text",
            log_msg="Error processing text message",
        )
