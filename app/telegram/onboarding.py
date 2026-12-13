from __future__ import annotations

import asyncio
import html
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ApplicationHandlerStop, ContextTypes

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
from app.telegram.callbacks import answer_callback_safe
from app.telegram.handlers import build_start_welcome_html, send_typing_safe
from app.telegram.llm_setup import (
    build_provider_selection_keyboard,
    handle_llm_callback,
    handle_llm_text_input,
    has_active_llm_setup_state,
)

logger = logging.getLogger(__name__)

_ONBOARDING_STATES_KEY = "onboarding_states"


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


async def resolve_user_i18n(
    context: ContextTypes.DEFAULT_TYPE,
    user: UserRecord,
) -> UserI18nView:
    """Resolve a user's localized UI view, regenerating ephemeral locales lazily if needed."""
    i18n: I18nService = context.bot_data["i18n"]
    if not user.language_code:
        return i18n.for_user("en-US", iana_timezone=user.iana_timezone)

    if i18n.has_cached_locale(user.language_code):
        return i18n.for_user(
            user.language_code,
            language_name=user.language_name,
            iana_timezone=user.iana_timezone,
        )

    db: Database = context.bot_data["db"]
    settings: Settings = context.bot_data["settings"]
    llm_config = await db.get_user_llm_config(user.telegram_user_id)
    view = await i18n.ensure_locale(
        user.language_code,
        language_name=user.language_name or user.language_code,
        iana_timezone=user.iana_timezone or "UTC",
        llm_config=llm_config,
        raise_on_error=False,
    )
    bot = getattr(context, "bot", None)
    if bot is not None and i18n.has_cached_locale(user.language_code):
        await sync_user_commands(
            bot,
            user.telegram_user_id,
            is_admin_user=is_admin(user, settings),
            i18n=view,
        )
    return view


async def handle_onboarding_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group -1 gate enforcing 3-step per-user onboarding and lazy locale regeneration."""
    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]

    raw_token = extract_invite_token(update.message.text if update.message else None)
    if raw_token is not None and await handle_invite_redemption(update, context, raw_token):
        raise ApplicationHandlerStop

    user = await get_authorized_user(update, db)
    if user is None:
        raise ApplicationHandlerStop

    if not update.message:
        raise ApplicationHandlerStop

    uid = user.telegram_user_id
    msg_text = (update.message.text or "").strip()

    if has_active_llm_setup_state(context, uid):
        if await handle_llm_text_input(update, context):
            raise ApplicationHandlerStop

    if msg_text.startswith("/llm"):
        return

    state = get_user_onboarding_state(context, uid)
    needs_initial = not user.language_code or not user.iana_timezone
    is_reconfiguring = state.mode == "reconfigure" and state.stage != "idle"

    if not needs_initial and not is_reconfiguring:
        await resolve_user_i18n(context, user)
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
        if is_reconfiguring and msg_text.lower() in ("/cancel", "cancel"):
            state.reset()
            user_view = await resolve_user_i18n(context, user)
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

        await send_typing_safe(update.message.chat)
        try:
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
            except (ZoneInfoNotFoundError, ValueError):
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
    """Group -1 callback gate handling /llm setup and Step 2 onboarding confirmation."""
    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]
    settings: Settings = context.bot_data["settings"]

    user = await get_authorized_user(update, db)
    if user is None:
        raise ApplicationHandlerStop

    query = update.callback_query
    if not query or not query.data:
        raise ApplicationHandlerStop

    uid = user.telegram_user_id

    if query.data.startswith("llm:"):
        await handle_llm_callback(update, context)
        raise ApplicationHandlerStop

    if not query.data.startswith("onb:"):
        return

    await answer_callback_safe(query)
    state = get_user_onboarding_state(context, uid)

    async with state.lock:
        if query.data == "onb:cancel":
            was_reconfigure = state.mode == "reconfigure"
            state.reset()
            user_view = await resolve_user_i18n(context, user)
            msg = (
                user_view.msg("profile.lang_tz_cancelled")
                if was_reconfigure
                else i18n.onboarding("try_again_prompt")
            )
            await query.edit_message_text(msg, reply_markup=None)
            raise ApplicationHandlerStop

        if query.data == "onb:retry":
            state.language_code = None
            state.language_name = None
            state.iana_timezone = None
            state.stage = "awaiting_input"
            await query.edit_message_text(i18n.onboarding("try_again_prompt"), reply_markup=None)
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

            await query.edit_message_text(
                i18n.onboarding(
                    "translating",
                    language_name=html.escape(lang_name),
                    iana_timezone=html.escape(iana_tz),
                ),
                parse_mode="HTML",
                reply_markup=None,
            )

            llm_config = await db.get_user_llm_config(uid)
            try:
                user_view = await i18n.ensure_locale(
                    lang_code,
                    language_name=lang_name,
                    iana_timezone=iana_tz,
                    llm_config=llm_config,
                    raise_on_error=True,
                )
            except Exception:
                logger.exception("Onboarding catalog translation failed for user %s", uid)
                await query.edit_message_text(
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
                await sync_user_commands(
                    bot,
                    uid,
                    is_admin_user=is_admin(user, settings),
                    i18n=user_view,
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

            welcome_html = await build_start_welcome_html(db, user_view, uid)
            if query.message:
                await query.message.reply_html(welcome_html)
            raise ApplicationHandlerStop
