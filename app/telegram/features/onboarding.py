"""Inline callback handler for onboarding confirmation and Step 3 Coach Style selection."""

import html
import logging
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import ApplicationHandlerStop, ContextTypes

from app.ai.personas import CoachPersona
from app.db import Database, UserRecord
from app.i18n.service import I18nLike, I18nService
from app.observability import bind_user_context
from app.telegram.auth import get_authorized_user
from app.telegram.concurrency import get_user_locks
from app.telegram.deps import build_persona_keyboard_rows, get_observability_hub
from app.telegram.features.account import build_start_welcome_html
from app.telegram.features.llm_setup import handle_llm_callback
from app.telegram.features.onboarding_gate import (
    build_onboarding_confirm_keyboard,
    get_chat_type,
    resolve_user_i18n,
    sync_user_commands_if_stale,
)
from app.telegram.messaging import answer_callback_safe, edit_query_message_safe
from app.telegram.progress import keep_typing
from app.telegram.state import (
    CUSTOM_PERSONA_STATES_KEY,
    OnboardingState,
    clear_conflicting_text_states,
    clear_onboarding_state,
    get_or_create_onboarding_state,
    set_ephemeral_state,
)

logger = logging.getLogger(__name__)

_STEP2_CALLBACK_ACTIONS = frozenset({"onb:confirm", "onb:retry", "onb:cancel"})


def build_onboarding_coach_style_keyboard(i18n: I18nLike) -> InlineKeyboardMarkup:
    """Build the non-blocking Step 3 Coach Style selection keyboard for new users."""
    rows = build_persona_keyboard_rows(i18n, prefix="onb")
    rows.append(
        [
            InlineKeyboardButton(
                i18n.button("onb_keep_default"),
                callback_data="onb:keep_default",
            )
        ]
    )
    return InlineKeyboardMarkup(rows)


async def handle_onboarding_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group -1 callback gate enforcing private chat, /llm setup, and onboarding confirmation."""
    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]

    query = update.callback_query
    chat_type = get_chat_type(update)
    if chat_type is not None and chat_type != ChatType.PRIVATE:
        if query is not None:
            await answer_callback_safe(query, i18n.msg("errors.private_chat_only"), show_alert=True)
        raise ApplicationHandlerStop

    user = await get_authorized_user(update, db)
    if user is None:
        if query is not None:
            await answer_callback_safe(query)
        raise ApplicationHandlerStop
    if not query or not query.data:
        raise ApplicationHandlerStop

    uid = user.telegram_user_id

    if query.data.startswith("llm:"):
        await handle_llm_callback(update, context, active_user=user)
        raise ApplicationHandlerStop

    if query.data.startswith("fb:"):
        return

    if (
        not user.language_code or not user.iana_timezone
    ) and query.data not in _STEP2_CALLBACK_ACTIONS:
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

    with bind_user_context(uid, hub=get_observability_hub(getattr(context, "bot_data", None))):
        async with get_user_locks(context.bot_data).acquire(uid):
            fresh_user = await db.get_user(uid)
            if fresh_user is None:
                raise ApplicationHandlerStop
            user = fresh_user
            state = get_or_create_onboarding_state(context.bot_data, uid)
            await _dispatch_onboarding_action(
                update=update,
                context=context,
                query=query,
                db=db,
                i18n=i18n,
                user=user,
                uid=uid,
                state=state,
            )


async def _dispatch_onboarding_action(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    db: Database,
    i18n: I18nService,
    user: UserRecord,
    uid: int,
    state: OnboardingState,
) -> None:
    """Execute one locked onboarding callback action inside the bound user context."""
    if query.data == "onb:cancel":
        was_reconfigure = state.mode == "reconfigure"
        clear_onboarding_state(context.bot_data, uid)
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
        clear_conflicting_text_states(context.bot_data, uid, keep=CUSTOM_PERSONA_STATES_KEY)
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
        await edit_query_message_safe(query, i18n.onboarding("try_again_prompt"), reply_markup=None)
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
                reply_markup=build_onboarding_confirm_keyboard(i18n, allow_cancel=was_reconfigure),
            )
            raise ApplicationHandlerStop from None

        await db.update_user_locale(
            uid,
            language_code=user_view.language_code,
            language_name=lang_name,
            iana_timezone=iana_tz,
        )
        clear_onboarding_state(context.bot_data, uid)

        await sync_user_commands_if_stale(context, user=user, view=user_view, i18n=i18n, force=True)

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
