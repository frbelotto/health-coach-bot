"""User profile, Coach Style personas, weekly summary schedule, and related text captures."""

import html
import logging
import re
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.ai.personas import CoachBehaviorConfig, CoachPersona
from app.db import Database, UserRecord
from app.i18n.service import I18nLike
from app.llm_types import MAX_CUSTOM_PERSONA_CHARS, PROVIDER_PRESETS
from app.telegram.deps import (
    authorized_user_context,
    build_persona_keyboard_rows,
)
from app.telegram.features.account import build_start_welcome_html
from app.telegram.features.coach import handle_strategy_callback
from app.telegram.features.llm_views import render_llm_entry_view
from app.telegram.formatters import (
    format_coach_style_menu,
    format_profile,
    format_weekly_schedule_label,
)
from app.telegram.messaging import edit_query_message_safe, reply_html_safe
from app.telegram.state import (
    CUSTOM_PERSONA_STATES_KEY,
    WEEKLY_TIME_STATES_KEY,
    clear_conflicting_text_states,
    get_ephemeral_state,
    pop_ephemeral_state,
    set_ephemeral_state,
    start_onboarding_state,
)

logger = logging.getLogger(__name__)
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def build_profile_keyboard(user: UserRecord, *, i18n: I18nLike) -> InlineKeyboardMarkup:
    """Build the inline account-settings keyboard attached to /profile."""
    weekly_btn = (
        i18n.button("profile_weekly_on")
        if user.weekly_summary_enabled
        else i18n.button("profile_weekly_off")
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    i18n.button("profile_coach_style"), callback_data="prof:coach"
                ),
                InlineKeyboardButton(
                    i18n.button("profile_strategy"), callback_data="prof:strategy"
                ),
            ],
            [
                InlineKeyboardButton(i18n.button("profile_lang_tz"), callback_data="prof:lang_tz"),
                InlineKeyboardButton(weekly_btn, callback_data="prof:toggle_weekly"),
            ],
            [
                InlineKeyboardButton(
                    i18n.button("profile_weekly_schedule"), callback_data="prof:schedule"
                ),
                InlineKeyboardButton(i18n.button("profile_llm"), callback_data="prof:llm"),
            ],
        ]
    )


def build_coach_style_keyboard(user: UserRecord, *, i18n: I18nLike) -> InlineKeyboardMarkup:
    """Build the /profile -> Coach Style submenu keyboard (5 presets + Custom + 2 toggles)."""
    cfg = CoachBehaviorConfig.from_user(user)
    history_btn = i18n.button(
        "coach_history_on" if cfg.history_feedback_enabled else "coach_history_off"
    )
    heni_btn = i18n.button("coach_heni_on" if cfg.life_impact_enabled else "coach_heni_off")
    rows = build_persona_keyboard_rows(i18n, prefix="prof", active_persona=cfg.persona)
    rows.extend(
        [
            [InlineKeyboardButton(history_btn, callback_data="prof:toggle_history")],
            [InlineKeyboardButton(heni_btn, callback_data="prof:toggle_heni")],
            [InlineKeyboardButton(i18n.button("profile_back"), callback_data="prof:back")],
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_weekly_days_keyboard(i18n: I18nLike) -> InlineKeyboardMarkup:
    """Build day-of-week selector buttons for custom weekly summary scheduling."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(i18n.button(f"day_{d}"), callback_data=f"prof:wday:{d}")
                for d in range(4)
            ],
            [
                InlineKeyboardButton(i18n.button(f"day_{d}"), callback_data=f"prof:wday:{d}")
                for d in range(4, 7)
            ],
            [InlineKeyboardButton(i18n.button("profile_back"), callback_data="prof:back")],
        ]
    )


def build_weekly_hours_keyboard(day: int, i18n: I18nLike) -> InlineKeyboardMarkup:
    """Build preset hour buttons for a chosen weekly summary day."""
    preset_hours = (7, 8, 9, 12, 18, 19, 20, 21, 22)
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(f"{h:02d}:00", callback_data=f"prof:whour:{day}:{h}")
            for h in preset_hours[idx : idx + 3]
        ]
        for idx in range(0, len(preset_hours), 3)
    ]
    rows.append([InlineKeyboardButton(i18n.button("profile_back"), callback_data="prof:back")])
    return InlineKeyboardMarkup(rows)


async def render_profile_message(
    db: Database,
    user: UserRecord,
    i18n: I18nLike,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build localized /profile HTML and inline settings keyboard for a user."""
    profile = await db.get_user_profile(user.telegram_user_id)
    llm_cfg = await db.get_user_llm_config(user.telegram_user_id)
    llm_label = (
        f"{PROVIDER_PRESETS[llm_cfg.provider].display_name} ({llm_cfg.masked_api_key})"
        if llm_cfg is not None
        else None
    )
    has_oauth = (await db.get_oauth_tokens(user.telegram_user_id)) is not None
    text = format_profile(
        profile,
        i18n=i18n,
        user=user,
        llm_provider_label=llm_label,
        has_oauth=has_oauth,
    )
    return text, build_profile_keyboard(user, i18n=i18n)


async def cmd_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /profile deterministically to display/clear the user's profile and settings."""
    if not update.message or not update.effective_user:
        return
    db: Database = context.bot_data["db"]
    async with authorized_user_context(update, context) as auth:
        if auth is None:
            return
        user, i18n = auth
        user_id = user.telegram_user_id
        clear_conflicting_text_states(context.bot_data, user_id)

        if context.args and context.args[0].lower() in ("clear", "reset"):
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

        text, keyboard = await render_profile_message(db, user, i18n)
    await reply_html_safe(update.message, text, reply_markup=keyboard)


async def _edit_coach_menu(
    query: Any, user: UserRecord, i18n: I18nLike, *, switched: bool = False
) -> None:
    """Render and edit the Coach Style submenu message."""
    await edit_query_message_safe(
        query,
        text=format_coach_style_menu(user, i18n=i18n, switched=switched),
        parse_mode="HTML",
        reply_markup=build_coach_style_keyboard(user, i18n=i18n),
    )


async def _edit_profile_view(query: Any, db: Database, user: UserRecord, i18n: I18nLike) -> None:
    """Render and edit the top-level /profile view."""
    text, kb = await render_profile_message(db, user, i18n)
    await edit_query_message_safe(query, text=text, parse_mode="HTML", reply_markup=kb)


async def _handle_coach_style_callback(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    target: str,
    active_user: UserRecord,
    db: Database,
    i18n: I18nLike,
    time_states: dict[int, Any],
    custom_states: dict[int, Any],
) -> None:
    """Handle Coach Style persona selection and opt-in toggle callbacks."""
    user_id = active_user.telegram_user_id
    if target == "coach":
        time_states.pop(user_id, None)
        await _edit_coach_menu(query, active_user, i18n)
        return
    if target.startswith("persona:"):
        try:
            chosen = CoachPersona(target.split(":", 1)[1])
        except ValueError:
            return
        if chosen == CoachPersona.CUSTOM:
            return
        time_states.pop(user_id, None)
        updated_user = await db.update_user_coach_settings(user_id, persona=chosen.value)
        await db.clear_coach_messages(user_id)
        await _edit_coach_menu(query, updated_user, i18n, switched=True)
        return
    if target == "persona_custom":
        clear_conflicting_text_states(context.bot_data, user_id, keep=CUSTOM_PERSONA_STATES_KEY)
        set_ephemeral_state(custom_states, user_id, "profile")
        back_kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(i18n.button("profile_back"), callback_data="prof:coach")]]
        )
        await edit_query_message_safe(
            query,
            text=i18n.msg("coach_style.custom_prompt_ask"),
            parse_mode="HTML",
            reply_markup=back_kb,
        )
        return
    field_kwarg = (
        {"history_feedback_enabled": not active_user.coach_history_feedback_enabled}
        if target == "toggle_history"
        else {"life_impact_enabled": not active_user.coach_life_impact_enabled}
    )
    await _edit_coach_menu(query, await db.update_user_coach_settings(user_id, **field_kwarg), i18n)


async def _handle_weekly_schedule_callback(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    target: str,
    active_user: UserRecord,
    db: Database,
    i18n: I18nLike,
    time_states: dict[int, Any],
) -> None:
    """Handle weekly summary enable/disable toggle and day/hour selector callbacks."""
    user_id = active_user.telegram_user_id
    if target in ("toggle_weekly", "schedule"):
        has_schedule = (
            active_user.weekly_summary_day_of_week is not None
            and active_user.weekly_summary_hour is not None
            and active_user.weekly_summary_minute is not None
        )
        if target == "toggle_weekly" and has_schedule:
            updated_user = await db.update_user_weekly_summary(
                user_id, enabled=not active_user.weekly_summary_enabled
            )
            await _edit_profile_view(query, db, updated_user, i18n)
            return
        time_states.pop(user_id, None)
        schedule = (
            format_weekly_schedule_label(active_user, i18n=i18n) if target == "schedule" else None
        )
        current_display = (
            f"{html.escape(schedule[0])} {schedule[1]}"
            if schedule is not None
            else html.escape(i18n.msg("profile.weekly_not_set"))
        )
        await edit_query_message_safe(
            query,
            text=i18n.msg(
                "profile.weekly_pick_day",
                current=current_display,
                timezone=html.escape(i18n.iana_timezone),
            ),
            parse_mode="HTML",
            reply_markup=build_weekly_days_keyboard(i18n),
        )
        return
    if target.startswith("wday:"):
        try:
            day_idx = int(target.split(":", 1)[1])
            if not 0 <= day_idx <= 6:
                raise ValueError
        except ValueError:
            return
        clear_conflicting_text_states(context.bot_data, user_id, keep=WEEKLY_TIME_STATES_KEY)
        set_ephemeral_state(time_states, user_id, day_idx)
        await edit_query_message_safe(
            query,
            text=i18n.msg(
                "profile.weekly_pick_hour",
                day=html.escape(i18n.button(f"day_{day_idx}")),
                timezone=html.escape(i18n.iana_timezone),
            ),
            parse_mode="HTML",
            reply_markup=build_weekly_hours_keyboard(day_idx, i18n),
        )
        return
    parts = target.split(":")
    if len(parts) != 3:
        return
    try:
        updated_user = await db.update_user_weekly_summary(
            user_id, enabled=True, day_of_week=int(parts[1]), hour=int(parts[2]), minute=0
        )
    except ValueError:
        return
    time_states.pop(user_id, None)
    await _edit_profile_view(query, db, updated_user, i18n)


async def handle_profile_callback(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    target: str,
    active_user: UserRecord,
    db: Database,
    i18n: I18nLike,
) -> None:
    """Handle ``prof:*`` inline callbacks (caller holds ``UserLockManager``)."""
    user_id = active_user.telegram_user_id
    time_states: dict[int, Any] = context.bot_data.setdefault(WEEKLY_TIME_STATES_KEY, {})
    custom_states: dict[int, Any] = context.bot_data.setdefault(CUSTOM_PERSONA_STATES_KEY, {})
    if target != "persona_custom":
        custom_states.pop(user_id, None)

    if target in ("coach", "persona_custom", "toggle_history", "toggle_heni") or target.startswith(
        "persona:"
    ):
        await _handle_coach_style_callback(
            context=context,
            query=query,
            target=target,
            active_user=active_user,
            db=db,
            i18n=i18n,
            time_states=time_states,
            custom_states=custom_states,
        )
        return
    if target in ("toggle_weekly", "schedule") or target.startswith(("wday:", "whour:")):
        await _handle_weekly_schedule_callback(
            context=context,
            query=query,
            target=target,
            active_user=active_user,
            db=db,
            i18n=i18n,
            time_states=time_states,
        )
        return
    time_states.pop(user_id, None)
    if target == "strategy":
        await handle_strategy_callback(
            update=update, context=context, query=query, active_user=active_user, db=db, i18n=i18n
        )
    elif target == "lang_tz":
        if await db.get_user_llm_config(user_id) is None:
            await edit_query_message_safe(query, text=i18n.msg("llm.not_configured"))
            return
        clear_conflicting_text_states(context.bot_data, user_id)
        start_onboarding_state(context.bot_data, user_id, mode="reconfigure")
        await edit_query_message_safe(
            query, text=i18n.msg("profile.lang_tz_prompt"), parse_mode="HTML"
        )
    elif target == "llm":
        panel_html, kb = await render_llm_entry_view(db, user_id)
        await edit_query_message_safe(query, text=panel_html, parse_mode="HTML", reply_markup=kb)
    elif target == "back":
        await _edit_profile_view(query, db, active_user, i18n)


async def handle_profile_text_capture(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    user: UserRecord,
    i18n: I18nLike,
    text: str,
) -> bool:
    """Capture custom Coach persona prompt or weekly summary ``HH:MM`` text if active."""
    if update.message is None:
        return False
    user_id = user.telegram_user_id

    custom_states: dict[int, Any] = context.bot_data.get(CUSTOM_PERSONA_STATES_KEY, {})
    custom_return_to = get_ephemeral_state(custom_states, user_id)
    if custom_return_to is not None:
        if len(text) > MAX_CUSTOM_PERSONA_CHARS:
            await reply_html_safe(
                update.message,
                i18n.msg(
                    "coach_style.custom_too_long",
                    length=len(text),
                    max_len=MAX_CUSTOM_PERSONA_CHARS,
                ),
            )
            return True
        pop_ephemeral_state(custom_states, user_id)
        updated_user = await db.update_user_coach_settings(
            user_id, persona="custom", custom_prompt=text
        )
        await db.clear_coach_messages(user_id)
        if custom_return_to == "onboarding":
            await reply_html_safe(update.message, i18n.msg("coach_style.custom_saved"))
            await reply_html_safe(update.message, await build_start_welcome_html(db, i18n, user_id))
        else:
            await reply_html_safe(
                update.message,
                format_coach_style_menu(updated_user, i18n=i18n, switched=True),
                reply_markup=build_coach_style_keyboard(updated_user, i18n=i18n),
            )
        return True

    time_states: dict[int, Any] = context.bot_data.get(WEEKLY_TIME_STATES_KEY, {})
    day_idx = get_ephemeral_state(time_states, user_id)
    if day_idx is not None:
        match = _HHMM_RE.match(text)
        if not match:
            await reply_html_safe(update.message, i18n.msg("profile.weekly_invalid_time"))
            return True
        hour_val, min_val = int(match.group(1)), int(match.group(2))
        if not (0 <= hour_val <= 23 and 0 <= min_val <= 59):
            await reply_html_safe(update.message, i18n.msg("profile.weekly_invalid_time"))
            return True
        pop_ephemeral_state(time_states, user_id)
        updated_user = await db.update_user_weekly_summary(
            user_id, enabled=True, day_of_week=day_idx, hour=hour_val, minute=min_val
        )
        prof_text, prof_kb = await render_profile_message(db, updated_user, i18n)
        await reply_html_safe(update.message, prof_text, reply_markup=prof_kb)
        return True

    return False
