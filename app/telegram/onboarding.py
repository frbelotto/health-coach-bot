from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop, ContextTypes

from app.ai.personas import PRESET_PERSONAS, CoachPersona
from app.config import Settings
from app.db import Database, UserRecord
from app.i18n.service import I18nService, UserI18nView, normalize_language_code
from app.i18n.translator import parse_onboarding_input
from app.telegram.admin import (
    extract_invite_token,
    get_authorized_user,
    handle_invite_redemption,
    is_admin,
    sync_user_commands,
)
from app.telegram.callbacks import (
    CUSTOM_PERSONA_STATES_KEY,
    answer_callback_safe,
    set_ephemeral_state,
)
from app.telegram.handlers import build_start_welcome_html
from app.telegram.llm_setup import (
    build_provider_selection_keyboard,
    clear_llm_setup_state,
    handle_llm_callback,
    handle_llm_text_input,
    has_active_llm_setup_state,
)
from app.telegram.progress import ProgressTracker, edit_query_message_safe, keep_typing

logger = logging.getLogger(__name__)

_ONBOARDING_STATES_KEY = "onboarding_states"
_STEP2_CALLBACK_ACTIONS = frozenset({"onb:confirm", "onb:retry", "onb:cancel"})


def _get_chat_type(update: Update) -> str | None:
    """Return the update's chat type string when available, or None for minimal mocks."""
    chat = getattr(update, "effective_chat", None)
    chat_type = getattr(chat, "type", None) if chat is not None else None
    if chat_type is None:
        msg = getattr(update, "message", None)
        if msg is None:
            query = getattr(update, "callback_query", None)
            msg = getattr(query, "message", None) if query is not None else None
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


@dataclass(slots=True)
class OnboardingState:
    """Ephemeral per-user onboarding/reconfiguration state kept in memory until confirmed."""

    stage: Literal["idle", "awaiting_input", "awaiting_confirmation"] = "idle"
    mode: Literal["initial", "reconfigure"] = "initial"
    language_code: str | None = None
    language_name: str | None = None
    iana_timezone: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def reset(self) -> None:
        self.stage = "idle"
        self.mode = "initial"
        self.language_code = None
        self.language_name = None
        self.iana_timezone = None


def _get_onboarding_states(context: ContextTypes.DEFAULT_TYPE) -> dict[int, OnboardingState]:
    return context.bot_data.setdefault(_ONBOARDING_STATES_KEY, {})


def get_user_onboarding_state(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> OnboardingState:
    """Return (creating if needed) the per-user OnboardingState."""
    return _get_onboarding_states(context).setdefault(user_id, OnboardingState())


def start_locale_reconfiguration(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> OnboardingState:
    """Place an existing user into language/timezone reconfiguration mode."""
    state = get_user_onboarding_state(context, user_id)
    state.stage = "awaiting_input"
    state.mode = "reconfigure"
    state.language_code = None
    state.language_name = None
    state.iana_timezone = None
    return state


def build_onboarding_coach_style_keyboard(
    i18n: I18nService | UserI18nView,
) -> InlineKeyboardMarkup:
    """Build the non-blocking Step 3 Coach Style selection keyboard for new users."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    i18n.button(f"persona_{PRESET_PERSONAS[0].value}"),
                    callback_data=f"onb:persona:{PRESET_PERSONAS[0].value}",
                ),
                InlineKeyboardButton(
                    i18n.button(f"persona_{PRESET_PERSONAS[1].value}"),
                    callback_data=f"onb:persona:{PRESET_PERSONAS[1].value}",
                ),
            ],
            [
                InlineKeyboardButton(
                    i18n.button(f"persona_{PRESET_PERSONAS[2].value}"),
                    callback_data=f"onb:persona:{PRESET_PERSONAS[2].value}",
                ),
                InlineKeyboardButton(
                    i18n.button(f"persona_{PRESET_PERSONAS[3].value}"),
                    callback_data=f"onb:persona:{PRESET_PERSONAS[3].value}",
                ),
            ],
            [
                InlineKeyboardButton(
                    i18n.button(f"persona_{PRESET_PERSONAS[4].value}"),
                    callback_data=f"onb:persona:{PRESET_PERSONAS[4].value}",
                ),
                InlineKeyboardButton(
                    i18n.button("persona_custom"),
                    callback_data="onb:persona_custom",
                ),
            ],
            [
                InlineKeyboardButton(
                    i18n.button("onb_keep_default"),
                    callback_data="onb:keep_default",
                )
            ],
        ]
    )


def build_onboarding_confirm_keyboard(
    i18n: I18nService | UserI18nView,
    *,
    allow_cancel: bool = False,
) -> InlineKeyboardMarkup:
    """Build the confirmation keyboard for onboarding or locale reconfiguration."""
    row = [
        InlineKeyboardButton(i18n.onboarding("btn_confirm"), callback_data="onb:confirm"),
        InlineKeyboardButton(i18n.onboarding("btn_retry"), callback_data="onb:retry"),
    ]
    rows = [row]
    if allow_cancel:
        rows.append([InlineKeyboardButton(i18n.button("cancel"), callback_data="onb:cancel")])
    return InlineKeyboardMarkup(rows)


async def prompt_step2_language_timezone(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
) -> None:
    """Initialize Step 2 state and send the language/timezone prompt after Step 1 (/llm)."""
    i18n: I18nService = context.bot_data["i18n"]
    state = get_user_onboarding_state(context, user_id)
    state.stage = "awaiting_input"
    state.mode = "initial"
    if update.message:
        await update.message.reply_html(i18n.onboarding("step2_intro"))


async def _sync_user_commands_if_stale(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    user: UserRecord,
    view: UserI18nView,
    i18n: I18nService,
) -> None:
    """Re-sync a user's Telegram slash menu once per updated commands template hash.

    Intent:
        Ensure every active user sharing a cached locale refreshes their
        ``BotCommandScopeChat`` menu after template edits—not only the first user
        who triggered locale regeneration.
    """
    bot = getattr(context, "bot", None)
    if bot is None:
        return
    bot_data = getattr(context, "bot_data", None)
    synced_hashes: dict[int, str] | None = (
        bot_data.setdefault("synced_command_hashes", {}) if isinstance(bot_data, dict) else None
    )
    target_hash = i18n.commands_template_hash
    if synced_hashes is not None and synced_hashes.get(user.telegram_user_id) == target_hash:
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
    """Resolve a user's localized UI view, regenerating ephemeral locales lazily if needed.

    Intent:
        Serve cached locales without overhead while showing a temporary silent
        progress bubble whenever a cold non-English locale triggers LLM translation.
    """
    i18n: I18nService = context.bot_data["i18n"]
    if not user.language_code:
        return i18n.for_user("en-US", iana_timezone=user.iana_timezone)

    if i18n.has_cached_locale(user.language_code):
        view = i18n.for_user(
            user.language_code,
            language_name=user.language_name,
            iana_timezone=user.iana_timezone,
        )
        await _sync_user_commands_if_stale(context, user=user, view=view, i18n=i18n)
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
        await _sync_user_commands_if_stale(context, user=user, view=view, i18n=i18n)
    return view


async def handle_onboarding_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group -1 gate enforcing private chat, 3-step onboarding, and lazy locale regeneration."""
    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]

    msg_text = (update.message.text or "").strip() if update.message else ""
    chat_type = _get_chat_type(update)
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
    if user is None:
        raise ApplicationHandlerStop

    if not update.message:
        raise ApplicationHandlerStop

    uid = user.telegram_user_id

    if _is_slash_command(msg_text, "llm"):
        return

    if _is_slash_command(msg_text, "cancel") and has_active_llm_setup_state(context, uid):
        clear_llm_setup_state(context, uid)
        await update.message.reply_text("❌ AI provider setup cancelled. Run /llm anytime.")
        raise ApplicationHandlerStop

    if has_active_llm_setup_state(context, uid):
        if await handle_llm_text_input(update, context):
            raise ApplicationHandlerStop

    state = get_user_onboarding_state(context, uid)
    needs_initial = not user.language_code or not user.iana_timezone
    is_reconfiguring = state.mode == "reconfigure" and state.stage != "idle"

    if not needs_initial and not is_reconfiguring:
        await resolve_user_i18n(context, user, update=update)
        return

    # Step 1: BYOK LLM Setup (English UI, 0 LLM calls)
    llm_config = await db.get_user_llm_config(uid)
    if llm_config is None:
        if is_reconfiguring:
            state.reset()
        await update.message.reply_html(
            i18n.onboarding("step1_welcome"),
            reply_markup=build_provider_selection_keyboard(show_back=False),
        )
        raise ApplicationHandlerStop

    # Step 2: Language & Timezone Setup (using user's own BYOK key)
    async with state.lock:
        fresh_user = await db.get_user(uid)
        if fresh_user is None:
            raise ApplicationHandlerStop
        user = fresh_user
        needs_initial = not user.language_code or not user.iana_timezone
        is_reconfiguring = state.mode == "reconfigure" and state.stage != "idle"
        if not needs_initial and not is_reconfiguring:
            await resolve_user_i18n(context, user, update=update)
            return

        if is_reconfiguring and (
            _is_slash_command(msg_text, "cancel") or msg_text.lower() == "cancel"
        ):
            state.reset()
            user_view = await resolve_user_i18n(context, user, update=update)
            await update.message.reply_text(user_view.msg("profile.lang_tz_cancelled"))
            raise ApplicationHandlerStop

        if state.stage == "idle":
            state.stage = "awaiting_input"
            state.mode = "initial"
            await update.message.reply_html(i18n.onboarding("welcome"))
            raise ApplicationHandlerStop

        is_command = msg_text.startswith("/")
        if not msg_text or is_command:
            await update.message.reply_html(i18n.onboarding("non_text_reminder"))
            raise ApplicationHandlerStop

        bot = getattr(context, "bot", None)
        chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
        try:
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
            except ValueError:
                pass

        tz_error_note = parsed.ambiguity_note.strip()
        if not parsed.missing_timezone and parsed.iana_timezone:
            candidate_tz = parsed.iana_timezone.strip()
            try:
                ZoneInfo(candidate_tz)
                state.iana_timezone = candidate_tz
            except ZoneInfoNotFoundError, ValueError:
                tz_error_note = tz_error_note or f"unknown timezone '{candidate_tz}'"

        has_lang = bool(state.language_code and state.language_name)
        has_tz = bool(state.iana_timezone)

        if has_lang and has_tz:
            assert state.language_code and state.language_name and state.iana_timezone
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
        if not has_lang and not has_tz:
            await update.message.reply_html(i18n.onboarding("missing_both"))
        elif not has_lang and has_tz:
            assert state.iana_timezone
            await update.message.reply_html(
                i18n.onboarding("missing_language", iana_timezone=html.escape(state.iana_timezone))
            )
        elif has_lang and tz_error_note:
            assert state.language_name and state.language_code
            await update.message.reply_html(
                i18n.onboarding(
                    "invalid_timezone",
                    language_name=html.escape(state.language_name),
                    language_code=html.escape(state.language_code),
                    ambiguity_note=html.escape(tz_error_note),
                )
            )
        else:
            assert state.language_name and state.language_code
            await update.message.reply_html(
                i18n.onboarding(
                    "missing_timezone",
                    language_name=html.escape(state.language_name),
                    language_code=html.escape(state.language_code),
                )
            )
        raise ApplicationHandlerStop


async def handle_onboarding_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group -1 callback gate enforcing private chat, /llm setup, and onboarding confirmation."""
    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]
    settings: Settings = context.bot_data["settings"]

    query = update.callback_query
    chat_type = _get_chat_type(update)
    if chat_type is not None and chat_type != ChatType.PRIVATE:
        if query is not None:
            await answer_callback_safe(query, i18n.msg("errors.private_chat_only"), show_alert=True)
        raise ApplicationHandlerStop

    user = await get_authorized_user(update, db)
    if user is None:
        raise ApplicationHandlerStop

    if not query or not query.data:
        raise ApplicationHandlerStop

    uid = user.telegram_user_id

    if query.data.startswith("llm:"):
        await handle_llm_callback(update, context)
        raise ApplicationHandlerStop

    if not user.language_code or not user.iana_timezone:
        if query.data not in _STEP2_CALLBACK_ACTIONS:
            await answer_callback_safe(
                query,
                "Please finish setup first (/llm, then your language & timezone).",
                show_alert=True,
            )
            raise ApplicationHandlerStop

    if not query.data.startswith("onb:"):
        await resolve_user_i18n(context, user, update=update)
        return

    await answer_callback_safe(query)
    state = get_user_onboarding_state(context, uid)

    async with state.lock:
        if query.data == "onb:cancel":
            was_reconfigure = state.mode == "reconfigure"
            state.reset()
            user_view = await resolve_user_i18n(context, user, update=update)
            msg = (
                user_view.msg("profile.lang_tz_cancelled")
                if was_reconfigure
                else i18n.onboarding("try_again_prompt")
            )
            await edit_query_message_safe(query, msg, reply_markup=None)
            raise ApplicationHandlerStop

        if query.data == "onb:keep_default":
            user_view = await resolve_user_i18n(context, user, update=update)
            welcome_html = await build_start_welcome_html(db, user_view, uid)
            await edit_query_message_safe(query, welcome_html, parse_mode="HTML", reply_markup=None)
            raise ApplicationHandlerStop

        if query.data.startswith("onb:persona:"):
            slug = query.data.split(":", 2)[2]
            try:
                chosen = CoachPersona(slug)
            except ValueError:
                raise ApplicationHandlerStop from None
            if chosen != CoachPersona.CUSTOM:
                await db.update_user_coach_settings(uid, persona=chosen.value)
            user_view = await resolve_user_i18n(context, user, update=update)
            welcome_html = await build_start_welcome_html(db, user_view, uid)
            await edit_query_message_safe(query, welcome_html, parse_mode="HTML", reply_markup=None)
            raise ApplicationHandlerStop

        if query.data == "onb:persona_custom":
            user_view = await resolve_user_i18n(context, user, update=update)
            custom_states: dict[int, object] = context.bot_data.setdefault(
                CUSTOM_PERSONA_STATES_KEY, {}
            )
            set_ephemeral_state(custom_states, uid, "onboarding")
            await edit_query_message_safe(
                query,
                user_view.msg("coach_style.custom_prompt_ask"),
                parse_mode="HTML",
                reply_markup=None,
            )
            raise ApplicationHandlerStop

        if query.data == "onb:retry":
            state.language_code = None
            state.language_name = None
            state.iana_timezone = None
            state.stage = "awaiting_input"
            await edit_query_message_safe(
                query, i18n.onboarding("try_again_prompt"), reply_markup=None
            )
            raise ApplicationHandlerStop

        if query.data == "onb:confirm":
            if (
                state.stage != "awaiting_confirmation"
                or not state.language_code
                or not state.language_name
                or not state.iana_timezone
            ):
                state.stage = "awaiting_input"
                if query.message:
                    await query.message.reply_html(i18n.onboarding("welcome"))
                raise ApplicationHandlerStop

            lang_code = state.language_code
            lang_name = state.language_name
            iana_tz = state.iana_timezone
            was_reconfigure = state.mode == "reconfigure"

            await edit_query_message_safe(
                query,
                i18n.onboarding(
                    "translating",
                    language_name=html.escape(lang_name),
                    iana_timezone=html.escape(iana_tz),
                ),
                parse_mode="HTML",
                reply_markup=None,
            )

            llm_config = await db.get_user_llm_config(uid)
            bot = getattr(context, "bot", None)
            query_chat = getattr(query.message, "chat", None) if query.message else None
            effective_chat = getattr(update, "effective_chat", None)
            chat_id = (
                effective_chat.id if effective_chat is not None else getattr(query_chat, "id", None)
            )
            try:
                async with keep_typing(bot, chat_id, chat=query_chat):
                    user_view = await i18n.ensure_locale(
                        lang_code,
                        language_name=lang_name,
                        iana_timezone=iana_tz,
                        llm_config=llm_config,
                        raise_on_error=True,
                    )
            except Exception:
                logger.exception("Onboarding catalog translation failed for user %s", uid)
                await edit_query_message_safe(
                    query,
                    i18n.onboarding(
                        "translation_error",
                        language_name=html.escape(lang_name),
                        iana_timezone=html.escape(iana_tz),
                    ),
                    parse_mode="HTML",
                    reply_markup=build_onboarding_confirm_keyboard(
                        i18n, allow_cancel=was_reconfigure
                    ),
                )
                raise ApplicationHandlerStop from None

            await db.update_user_locale(
                uid,
                language_code=user_view.language_code,
                language_name=lang_name,
                iana_timezone=iana_tz,
            )
            state.reset()

            bot = getattr(context, "bot", None)
            if bot is not None:
                ok = await sync_user_commands(
                    bot,
                    uid,
                    is_admin_user=is_admin(user, settings),
                    i18n=user_view,
                )
                bot_data = getattr(context, "bot_data", None)
                if ok and isinstance(bot_data, dict):
                    bot_data.setdefault("synced_command_hashes", {})[uid] = (
                        i18n.commands_template_hash
                    )

            if was_reconfigure:
                if query.message:
                    await query.message.reply_html(
                        user_view.msg(
                            "profile.lang_tz_updated",
                            language=html.escape(f"{lang_name} ({user_view.language_code})"),
                            timezone=html.escape(iana_tz),
                        )
                    )
                raise ApplicationHandlerStop

            if query.message:
                await query.message.reply_html(
                    user_view.msg("onboarding.coach_style_prompt"),
                    reply_markup=build_onboarding_coach_style_keyboard(user_view),
                )
            raise ApplicationHandlerStop
