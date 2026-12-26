"""Group -1 message onboarding gate and lazy locale regeneration helpers."""

import html
import logging
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from app.config import Settings
from app.db import Database, UserRecord
from app.i18n.service import (
    I18nLike,
    I18nService,
    UserI18nView,
    i18n_for_user,
    normalize_language_code,
)
from app.i18n.translator import parse_onboarding_input
from app.observability import bind_user_context, suppress_diagnostics
from app.telegram.auth import (
    extract_invite_token,
    get_authorized_user,
    handle_invite_redemption,
    is_admin,
    sync_user_commands,
)
from app.telegram.concurrency import get_user_locks
from app.telegram.deps import get_observability_hub, resolve_reply_target
from app.telegram.features.feedback import handle_feedback_text_capture
from app.telegram.features.llm_setup import handle_llm_text_input
from app.telegram.features.llm_views import build_provider_selection_keyboard
from app.telegram.progress import ProgressTracker, keep_typing
from app.telegram.state import (
    FEEDBACK_STATES_KEY,
    SYNCED_COMMAND_HASHES_KEY,
    clear_llm_setup_state,
    clear_onboarding_state,
    get_ephemeral_state,
    get_or_create_onboarding_state,
    has_active_llm_setup_state,
    peek_onboarding_state,
)

logger = logging.getLogger(__name__)


def get_chat_type(update: Update) -> str | None:
    """Return the update's chat type string when available, or None for minimal mocks."""
    chat = getattr(update, "effective_chat", None)
    chat_type = getattr(chat, "type", None) if chat is not None else None
    if chat_type is None:
        msg = resolve_reply_target(update)
        msg_chat = getattr(msg, "chat", None) if msg is not None else None
        chat_type = getattr(msg_chat, "type", None) if msg_chat is not None else None
    return chat_type if isinstance(chat_type, str) else None


def _is_slash_command(text: str, command: str) -> bool:
    """Return True when ``text`` starts with ``/<command>`` (optionally ``@botname``)."""
    if not text:
        return False
    first_token = text.strip().split(maxsplit=1)[0].lower()
    base_cmd = first_token.split("@", 1)[0]
    return base_cmd == f"/{command.lower()}"


def build_onboarding_confirm_keyboard(
    i18n: I18nLike,
    *,
    allow_cancel: bool = False,
) -> InlineKeyboardMarkup:
    """Build the confirmation keyboard for onboarding or locale reconfiguration."""
    rows = [
        [
            InlineKeyboardButton(i18n.onboarding("btn_confirm"), callback_data="onb:confirm"),
            InlineKeyboardButton(i18n.onboarding("btn_retry"), callback_data="onb:retry"),
        ]
    ]
    if allow_cancel:
        rows.append([InlineKeyboardButton(i18n.button("cancel"), callback_data="onb:cancel")])
    return InlineKeyboardMarkup(rows)


async def sync_user_commands_if_stale(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user: UserRecord,
    view: UserI18nView,
    i18n: I18nService,
    force: bool = False,
) -> None:
    """Re-sync a user's Telegram slash menu once per updated commands template hash."""
    bot = getattr(context, "bot", None)
    if bot is None:
        return
    bot_data = getattr(context, "bot_data", None)
    synced_hashes: dict[int, str] | None = (
        bot_data.setdefault(SYNCED_COMMAND_HASHES_KEY, {}) if isinstance(bot_data, dict) else None
    )
    target_hash = i18n.commands_template_hash
    if (
        not force
        and synced_hashes is not None
        and synced_hashes.get(user.telegram_user_id) == target_hash
    ):
        return

    settings: Settings = context.bot_data["settings"]
    ok = await sync_user_commands(
        bot,
        user.telegram_user_id,
        is_admin_user=is_admin(user, settings),
        i18n=view,
    )
    if ok and synced_hashes is not None:
        synced_hashes[user.telegram_user_id] = target_hash


async def resolve_user_i18n(
    context: ContextTypes.DEFAULT_TYPE,
    user: UserRecord,
    *,
    update: Update | None = None,
) -> UserI18nView:
    """Resolve a user's localized UI view, regenerating ephemeral locales lazily if needed."""
    i18n: I18nService = context.bot_data["i18n"]
    if not user.language_code:
        return i18n_for_user(i18n, user)

    if i18n.has_cached_locale(user.language_code):
        view = i18n_for_user(i18n, user)
        await sync_user_commands_if_stale(context, user=user, view=view, i18n=i18n)
        return view

    db: Database = context.bot_data["db"]
    llm_config = await db.get_user_llm_config(user.telegram_user_id)
    effective_chat = getattr(update, "effective_chat", None) if update is not None else None
    if llm_config is not None and effective_chat is not None:
        msg = getattr(update, "message", None)
        bot = getattr(context, "bot", None)
        lang_label = user.language_name or user.language_code
        tz_label = user.iana_timezone or "UTC"
        async with ProgressTracker(
            bot,
            effective_chat.id,
            initial_text=i18n.onboarding(
                "translating",
                language_name=html.escape(lang_label),
                iana_timezone=html.escape(tz_label),
            ),
            slow_text=i18n.msg("progress.still_working"),
            reply_to_message_id=getattr(msg, "message_id", None),
            parse_mode="HTML",
            chat=getattr(msg, "chat", None),
        ):
            view = await i18n.ensure_locale(
                user.language_code,
                language_name=lang_label,
                iana_timezone=tz_label,
                llm_config=llm_config,
                raise_on_error=False,
            )
    else:
        view = await i18n.ensure_locale(
            user.language_code,
            language_name=user.language_name or user.language_code,
            iana_timezone=user.iana_timezone or "UTC",
            llm_config=llm_config,
            raise_on_error=False,
        )
    if i18n.has_cached_locale(user.language_code):
        await sync_user_commands_if_stale(context, user=user, view=view, i18n=i18n)
    return view


async def handle_onboarding_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group -1 gate enforcing private chat, 3-step onboarding, and lazy locale regeneration."""
    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]

    msg_text = (update.message.text or "").strip() if update.message else ""
    chat_type = get_chat_type(update)
    if chat_type is not None and chat_type != ChatType.PRIVATE:
        if update.message and msg_text.startswith("/"):
            try:
                await update.message.reply_text(i18n.msg("errors.private_chat_only"))
            except TelegramError as exc:
                logger.warning(
                    "Could not send private-chat-only notice in chat type %s: %s",
                    chat_type,
                    exc.__class__.__name__,
                )
        raise ApplicationHandlerStop

    raw_token = extract_invite_token(update.message.text if update.message else None)
    if raw_token is not None and await handle_invite_redemption(update, context, raw_token):
        raise ApplicationHandlerStop

    user = await get_authorized_user(update, db)
    if user is None or not update.message:
        raise ApplicationHandlerStop

    uid = user.telegram_user_id
    hub = get_observability_hub(getattr(context, "bot_data", None))

    if _is_slash_command(msg_text, "llm"):
        return

    if _is_slash_command(msg_text, "feedback"):
        return

    if _is_slash_command(msg_text, "cancel") and has_active_llm_setup_state(context.bot_data, uid):
        with suppress_diagnostics():
            async with get_user_locks(context.bot_data).acquire(uid):
                clear_llm_setup_state(context.bot_data, uid)
        await update.message.reply_text("❌ AI provider setup cancelled. Run /llm anytime.")
        raise ApplicationHandlerStop

    if has_active_llm_setup_state(context.bot_data, uid):
        with suppress_diagnostics():
            if await handle_llm_text_input(update, context):
                raise ApplicationHandlerStop

    fb_states = context.bot_data.get(FEEDBACK_STATES_KEY)
    has_feedback_state = (
        isinstance(fb_states, dict) and get_ephemeral_state(fb_states, uid) is not None
    )
    if has_feedback_state:
        if _is_slash_command(msg_text, "cancel"):
            return
        if not msg_text.startswith("/"):
            with bind_user_context(uid, hub=hub):
                async with get_user_locks(context.bot_data).acquire(uid):
                    view = i18n_for_user(i18n, user)
                    if await handle_feedback_text_capture(
                        update=update,
                        context=context,
                        db=db,
                        user=user,
                        i18n=view,
                        text=msg_text,
                    ):
                        raise ApplicationHandlerStop

    existing_state = peek_onboarding_state(context.bot_data, uid)
    needs_initial = not user.language_code or not user.iana_timezone
    is_reconfiguring = (
        existing_state is not None
        and existing_state.mode == "reconfigure"
        and existing_state.stage != "idle"
    )

    if not needs_initial and not is_reconfiguring:
        with bind_user_context(uid, hub=hub):
            await resolve_user_i18n(context, user, update=update)
        return

    # Step 1: BYOK LLM Setup (English UI, 0 LLM calls)
    llm_config = await db.get_user_llm_config(uid)
    if llm_config is None:
        if is_reconfiguring:
            async with get_user_locks(context.bot_data).acquire(uid):
                clear_onboarding_state(context.bot_data, uid)
        await update.message.reply_html(
            i18n.onboarding("step1_welcome"),
            reply_markup=build_provider_selection_keyboard(show_back=False),
        )
        raise ApplicationHandlerStop

    # Step 2: Language & Timezone Setup (using user's own BYOK key)
    async with get_user_locks(context.bot_data).acquire(uid):
        fresh_user = await db.get_user(uid)
        if fresh_user is None:
            raise ApplicationHandlerStop
        user = fresh_user
        state = get_or_create_onboarding_state(context.bot_data, uid)
        needs_initial = not user.language_code or not user.iana_timezone
        is_reconfiguring = state.mode == "reconfigure" and state.stage != "idle"
        if not needs_initial and not is_reconfiguring:
            await resolve_user_i18n(context, user, update=update)
            return

        if is_reconfiguring and (
            _is_slash_command(msg_text, "cancel") or msg_text.lower() == "cancel"
        ):
            clear_onboarding_state(context.bot_data, uid)
            user_view = await resolve_user_i18n(context, user, update=update)
            await update.message.reply_text(user_view.msg("profile.lang_tz_cancelled"))
            raise ApplicationHandlerStop

        if state.stage == "idle":
            state.stage = "awaiting_input"
            state.mode = "initial"
            await update.message.reply_html(i18n.onboarding("welcome"))
            raise ApplicationHandlerStop

        if not msg_text or msg_text.startswith("/"):
            await update.message.reply_html(i18n.onboarding("non_text_reminder"))
            raise ApplicationHandlerStop

        bot = getattr(context, "bot", None)
        chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
        try:
            with bind_user_context(uid, hub=hub):
                async with keep_typing(bot, chat_id, chat=update.message.chat):
                    parsed = await parse_onboarding_input(
                        llm_config,
                        msg_text,
                        existing_language_code=state.language_code,
                        existing_language_name=state.language_name,
                        existing_timezone=state.iana_timezone,
                    )
        except Exception:
            logger.exception("Error parsing onboarding input")
            await update.message.reply_text(i18n.onboarding("parse_error"))
            raise ApplicationHandlerStop from None

        if not parsed.missing_language and parsed.language_code and parsed.language_name:
            try:
                state.language_code = normalize_language_code(parsed.language_code)
                state.language_name = parsed.language_name.strip()
            except ValueError as exc:
                logger.debug("Ignoring invalid parsed language code: %s", exc)

        tz_error_note = parsed.ambiguity_note.strip()
        if not parsed.missing_timezone and parsed.iana_timezone:
            candidate_tz = parsed.iana_timezone.strip()
            try:
                ZoneInfo(candidate_tz)
                state.iana_timezone = candidate_tz
            except ZoneInfoNotFoundError, ValueError:
                tz_error_note = tz_error_note or f"unknown timezone '{candidate_tz}'"

        if state.language_code and state.language_name and state.iana_timezone:
            state.stage = "awaiting_confirmation"
            now_local = datetime.now(ZoneInfo(state.iana_timezone)).strftime("%Y-%m-%d %H:%M")
            await update.message.reply_html(
                i18n.onboarding(
                    "confirm_card",
                    language_name=html.escape(state.language_name),
                    language_code=html.escape(state.language_code),
                    iana_timezone=html.escape(state.iana_timezone),
                    current_local_time=now_local,
                ),
                reply_markup=build_onboarding_confirm_keyboard(
                    i18n, allow_cancel=(state.mode == "reconfigure")
                ),
            )
            raise ApplicationHandlerStop

        state.stage = "awaiting_input"
        if not state.language_code or not state.language_name:
            if not state.iana_timezone:
                await update.message.reply_html(i18n.onboarding("missing_both"))
            else:
                await update.message.reply_html(
                    i18n.onboarding(
                        "missing_language", iana_timezone=html.escape(state.iana_timezone)
                    )
                )
        elif tz_error_note:
            await update.message.reply_html(
                i18n.onboarding(
                    "invalid_timezone",
                    language_name=html.escape(state.language_name),
                    language_code=html.escape(state.language_code),
                    ambiguity_note=html.escape(tz_error_note),
                )
            )
        else:
            await update.message.reply_html(
                i18n.onboarding(
                    "missing_timezone",
                    language_name=html.escape(state.language_name),
                    language_code=html.escape(state.language_code),
                )
            )
        raise ApplicationHandlerStop
