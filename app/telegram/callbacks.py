from __future__ import annotations

import html
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from telegram import BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.ai.models import MealAnalysisResult
from app.ai.personas import PRESET_PERSONAS, CoachBehaviorConfig, CoachPersona
from app.ai.providers import PROVIDER_PRESETS
from app.config import Settings
from app.db import Database, UserRecord
from app.google_health.client import (
    GoogleHealthAPIError,
    GoogleHealthAuthError,
    GoogleHealthClient,
    ScopedGoogleHealthClient,
)
from app.google_health.models import (
    build_hydration_log_payload,
    build_nutrition_log_payload,
)
from app.google_health.queries import get_today_meal_context
from app.i18n.service import I18nService, UserI18nView
from app.oauth_server import build_authorization_url, revoke_google_token
from app.telegram.admin import get_authorized_user, is_admin
from app.telegram.announcements import (
    ADMIN_ANNOUNCE_DRAFTS_KEY,
    ADMIN_ANNOUNCE_STATES_KEY,
    AdminAnnouncementDraft,
    broadcast_admin_announcement,
)
from app.telegram.concurrency import get_user_locks
from app.telegram.formatters import (
    format_coach_style_menu,
    format_meal_preview,
    format_post_save_daily_totals,
    format_profile,
    format_weekly_schedule_label,
)
from app.telegram.media import (
    cleanup_media_files as _cleanup_media_files,
)
from app.telegram.media import (
    cleanup_user_media_dir as _cleanup_user_media_dir,
)
from app.telegram.messaging import edit_query_message_safe, send_message_safe

if TYPE_CHECKING:
    from app.telegram.retry_queue import RetryQueueService

logger = logging.getLogger(__name__)
I18nLike = I18nService | UserI18nView
WEEKLY_TIME_STATES_KEY = "weekly_time_states"
CUSTOM_PERSONA_STATES_KEY = "custom_persona_states"
IN_FLIGHT_DRAFT_IDS_KEY = "in_flight_draft_ids"
FINALIZED_CALLBACKS_KEY = "finalized_callback_actions"
_EPHEMERAL_STATE_TTL = timedelta(minutes=10)
_MAX_FINALIZED_CALLBACKS = 500
_PROCESSING_ANNOUNCE_SENTINEL = object()


def set_ephemeral_state(states: dict[int, Any], user_id: int, value: Any) -> None:
    """Store an expiring per-user UI text-input state entry (10-minute TTL)."""
    states[user_id] = (datetime.now(UTC) + _EPHEMERAL_STATE_TTL, value)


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


def purge_expired_ephemeral_states(bot_data: dict[str, Any]) -> None:
    """Remove expired entries from ephemeral text-input and pending barcode state dicts."""
    now = datetime.now(UTC)
    for key in (WEEKLY_TIME_STATES_KEY, CUSTOM_PERSONA_STATES_KEY, "barcode_pending"):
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


def _get_in_flight_drafts(bot_data: dict[str, Any]) -> set[int]:
    in_flight = bot_data.get(IN_FLIGHT_DRAFT_IDS_KEY)
    if not isinstance(in_flight, set):
        in_flight = set()
        bot_data[IN_FLIGHT_DRAFT_IDS_KEY] = in_flight
    return in_flight


def _finalized_key(user_id: int, action: str, target: str, query: Any) -> tuple[Any, ...] | None:
    msg_id = getattr(getattr(query, "message", None), "message_id", None)
    if isinstance(msg_id, int):
        return (user_id, action, target, msg_id)
    return None


def _is_already_finalized(bot_data: dict[str, Any], key: tuple[Any, ...] | None) -> bool:
    if key is None:
        return False
    finalized = bot_data.get(FINALIZED_CALLBACKS_KEY)
    return isinstance(finalized, dict) and key in finalized


def _mark_finalized(bot_data: dict[str, Any], key: tuple[Any, ...] | None) -> None:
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


async def _reply_callback_error_safe(
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    user_id: int,
    text: str,
    *,
    parse_mode: str | None = None,
) -> None:
    """Reply to a callback's message safely, falling back to bot.send_message if inaccessible."""
    msg = getattr(query, "message", None)
    if msg is not None and callable(getattr(msg, "reply_text", None)):
        try:
            if parse_mode:
                await msg.reply_text(text, parse_mode=parse_mode)
            else:
                await msg.reply_text(text)
            return
        except TelegramError as exc:
            logger.debug("Callback reply_text failed; falling back to send_message_safe: %s", exc)
    bot = getattr(context, "bot", None)
    if bot is not None:
        try:
            await send_message_safe(bot, chat_id=user_id, text=text, parse_mode=parse_mode)
        except TelegramError as exc:
            logger.warning("Failed to deliver callback fallback message: %s", exc)


async def answer_callback_safe(
    query: Any,
    text: str | None = None,
    *,
    show_alert: bool = False,
) -> None:
    """Acknowledge a callback query without aborting the handler on expiry or transient network errors."""
    try:
        if text is not None:
            await query.answer(text, show_alert=show_alert)
        else:
            await query.answer()
    except TelegramError as exc:
        logger.warning("Failed to answer callback query: %s", exc)


def build_draft_keyboard(
    draft_id: int,
    granularity_mode: str,
    has_multiple_items: bool,
    i18n: I18nLike,
) -> InlineKeyboardMarkup:
    """Build the inline keyboard for confirming, toggling granularity, or cancelling a meal draft."""
    buttons: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(i18n.button("save"), callback_data=f"save:{draft_id}")]
    ]
    second_row: list[InlineKeyboardButton] = []
    if has_multiple_items:
        toggle_label = (
            i18n.button("group") if granularity_mode == "separated" else i18n.button("split")
        )
        second_row.append(InlineKeyboardButton(toggle_label, callback_data=f"toggle:{draft_id}"))
    second_row.append(
        InlineKeyboardButton(i18n.button("cancel"), callback_data=f"cancel:{draft_id}")
    )
    buttons.append(second_row)
    return InlineKeyboardMarkup(buttons)


def build_undo_keyboard(entry_ids: list[int], i18n: I18nLike) -> InlineKeyboardMarkup:
    """Build the inline Undo keyboard for recently logged entries."""
    joined = ",".join(str(eid) for eid in entry_ids)
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(i18n.button("undo"), callback_data=f"undo:{joined}")]]
    )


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

    def _persona_btn(persona: CoachPersona, cb_data: str) -> InlineKeyboardButton:
        base_label = i18n.button(f"persona_{persona.value}")
        label = f"✅ {base_label}" if cfg.persona == persona else base_label
        return InlineKeyboardButton(label, callback_data=cb_data)

    history_btn = i18n.button(
        "coach_history_on" if cfg.history_feedback_enabled else "coach_history_off"
    )
    heni_btn = i18n.button("coach_heni_on" if cfg.life_impact_enabled else "coach_heni_off")

    rows: list[list[InlineKeyboardButton]] = [
        [
            _persona_btn(PRESET_PERSONAS[0], f"prof:persona:{PRESET_PERSONAS[0].value}"),
            _persona_btn(PRESET_PERSONAS[1], f"prof:persona:{PRESET_PERSONAS[1].value}"),
        ],
        [
            _persona_btn(PRESET_PERSONAS[2], f"prof:persona:{PRESET_PERSONAS[2].value}"),
            _persona_btn(PRESET_PERSONAS[3], f"prof:persona:{PRESET_PERSONAS[3].value}"),
        ],
        [
            _persona_btn(PRESET_PERSONAS[4], f"prof:persona:{PRESET_PERSONAS[4].value}"),
            _persona_btn(CoachPersona.CUSTOM, "prof:persona_custom"),
        ],
        [InlineKeyboardButton(history_btn, callback_data="prof:toggle_history")],
        [InlineKeyboardButton(heni_btn, callback_data="prof:toggle_heni")],
        [InlineKeyboardButton(i18n.button("profile_back"), callback_data="prof:back")],
    ]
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
            [
                InlineKeyboardButton(i18n.button("profile_back"), callback_data="prof:back"),
            ],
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
    settings: Settings,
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
        settings=settings,
        llm_provider_label=llm_label,
        has_oauth=has_oauth,
    )
    return text, build_profile_keyboard(user, i18n=i18n)


async def _rollback_created_entries(
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient,
    nutrition_names: list[str],
    hydration_names: list[str],
) -> bool:
    """Best-effort rollback of already-created Google Health entries after a partial save failure."""
    rollback_ok = True
    if nutrition_names:
        try:
            await gh_client.batch_delete("nutrition-log", nutrition_names)
        except Exception:
            logger.exception(
                "Failed to roll back nutrition-log entries during partial save failure"
            )
            rollback_ok = False
    if hydration_names:
        try:
            await gh_client.batch_delete("hydration-log", hydration_names)
        except Exception:
            logger.exception(
                "Failed to roll back hydration-log entries during partial save failure"
            )
            rollback_ok = False
    return rollback_ok


def _needs_user_lock(action: str, target: str) -> bool:
    """Return True when a callback action mutates per-user state and requires serialization."""
    if action in ("save", "cancel", "toggle", "undo", "ann"):
        return True
    if action == "deldata" and target == "confirm":
        return True
    if action == "prof":
        return target in (
            "strategy",
            "persona_custom",
            "toggle_history",
            "toggle_heni",
            "toggle_weekly",
            "lang_tz",
        ) or target.startswith(("persona:", "wday:", "whour:"))
    return False


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button callbacks for meal drafts (toggle, cancel, save) and undo."""
    query = update.callback_query
    if not query or not query.data:
        return

    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    raw_gh: GoogleHealthClient | None = context.bot_data.get("gh_client")
    i18n_service: I18nService = context.bot_data["i18n"]

    user = update.effective_user
    active_user = await get_authorized_user(update, db)
    if not user or active_user is None:
        await answer_callback_safe(
            query, i18n_service.msg("callbacks.unauthorized"), show_alert=True
        )
        return

    if query.data.startswith("llm:"):
        from app.telegram.llm_setup import handle_llm_callback

        await handle_llm_callback(update, context)
        return

    await answer_callback_safe(query)
    action, _, target = query.data.partition(":")
    logger.info("Callback action=%s target=%s (user=%s)", action, target, user.id)

    if _needs_user_lock(action, target):
        async with get_user_locks(context.bot_data).acquire(user.id):
            refreshed = await db.get_user(user.id)
            if refreshed is None:
                return
            active_user = refreshed
            i18n: UserI18nView | I18nService = i18n_service.for_user(
                active_user.language_code,
                language_name=active_user.language_name,
                iana_timezone=active_user.iana_timezone,
            )
            gh_client: GoogleHealthClient | ScopedGoogleHealthClient | None = (
                raw_gh.for_user(user.id, i18n.language_code)
                if raw_gh is not None and hasattr(raw_gh, "for_user")
                else raw_gh
            )
            await _dispatch_callback_action(
                update=update,
                context=context,
                query=query,
                action=action,
                target=target,
                user=user,
                active_user=active_user,
                settings=settings,
                db=db,
                gh_client=gh_client,
                raw_gh=raw_gh,
                i18n=i18n,
            )
        return

    i18n = i18n_service.for_user(
        active_user.language_code,
        language_name=active_user.language_name,
        iana_timezone=active_user.iana_timezone,
    )
    gh_client = (
        raw_gh.for_user(user.id, i18n.language_code)
        if raw_gh is not None and hasattr(raw_gh, "for_user")
        else raw_gh
    )
    await _dispatch_callback_action(
        update=update,
        context=context,
        query=query,
        action=action,
        target=target,
        user=user,
        active_user=active_user,
        settings=settings,
        db=db,
        gh_client=gh_client,
        raw_gh=raw_gh,
        i18n=i18n,
    )


async def _dispatch_callback_action(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    action: str,
    target: str,
    user: Any,
    active_user: UserRecord,
    settings: Settings,
    db: Database,
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient | None,
    raw_gh: GoogleHealthClient | None,
    i18n: UserI18nView | I18nService,
) -> None:
    """Execute a parsed inline callback action after authorization and optional user locking."""

    if action == "privacy" and target == "accept":
        await db.mark_privacy_accepted(user.id)
        google_url = await build_authorization_url(settings, db, user.id)
        await edit_query_message_safe(
            query,
            text=i18n.msg("auth.instructions", google_url=html.escape(google_url)),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    if action == "deldata":
        if target == "cancel":
            await edit_query_message_safe(query, text=i18n.msg("delete_data.cancelled"))
            return
        if target == "confirm":
            tokens = await db.get_oauth_tokens(user.id)
            if tokens is not None:
                await revoke_google_token(tokens.refresh_token or tokens.access_token)

            retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")
            if retry_queue is not None:
                retry_queue.cancel_all_for_user(user.id)

            for state_key in (
                WEEKLY_TIME_STATES_KEY,
                CUSTOM_PERSONA_STATES_KEY,
                ADMIN_ANNOUNCE_STATES_KEY,
                "onboarding_states",
                "llm_setup_states",
                "lang_tz_states",
                "barcode_pending",
            ):
                state_map = context.bot_data.get(state_key)
                if isinstance(state_map, dict):
                    state_map.pop(user.id, None)

            drafts_map = context.bot_data.get(ADMIN_ANNOUNCE_DRAFTS_KEY)
            if isinstance(drafts_map, dict):
                owned_ids = [
                    did
                    for did, d in drafts_map.items()
                    if getattr(d, "admin_user_id", None) == user.id
                ]
                for did in owned_ids:
                    drafts_map.pop(did, None)

            if active_user.role == "admin":
                media_paths = await db.reset_user_personal_data(user.id)
                if media_paths:
                    _cleanup_media_files(media_paths, settings.media_cache_dir)
                _cleanup_user_media_dir(settings.media_cache_dir, user.id)
                await edit_query_message_safe(query, text=i18n.msg("delete_data.done_admin"))
                return

            _, media_paths = await db.delete_user_completely(user.id)
            if media_paths:
                _cleanup_media_files(media_paths, settings.media_cache_dir)
            _cleanup_user_media_dir(settings.media_cache_dir, user.id)

            bot = getattr(context, "bot", None)
            if bot is not None and hasattr(bot, "delete_my_commands"):
                try:
                    await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=user.id))
                except Exception as exc:
                    logger.warning(
                        "Failed to clear BotCommandScopeChat for offboarded user %s: %s",
                        user.id,
                        exc,
                    )

            await edit_query_message_safe(query, text=i18n.msg("delete_data.done_member"))
            return
        return

    if action == "ann":
        if not is_admin(active_user, settings):
            await edit_query_message_safe(query, text=i18n.msg("callbacks.unauthorized"))
            return
        sub_action, _, draft_id = target.partition(":")
        drafts: dict[str, Any] = context.bot_data.setdefault(ADMIN_ANNOUNCE_DRAFTS_KEY, {})
        existing_draft = drafts.get(draft_id)
        if existing_draft is _PROCESSING_ANNOUNCE_SENTINEL:
            await answer_callback_safe(query)
            return
        draft: AdminAnnouncementDraft | None = drafts.pop(draft_id, None)
        if sub_action == "cancel":
            await edit_query_message_safe(
                query, text="❌ Admin broadcast cancelled.", reply_markup=None
            )
            return
        if sub_action == "confirm":
            if draft is None or draft.admin_user_id != user.id or draft.is_expired:
                await edit_query_message_safe(
                    query,
                    text="⏳ This broadcast preview has expired. Run /announce again.",
                    reply_markup=None,
                )
                return
            drafts[draft_id] = _PROCESSING_ANNOUNCE_SENTINEL
            try:
                await edit_query_message_safe(
                    query,
                    text="⏳ Translating and delivering announcement...",
                    reply_markup=None,
                )
                stats = await broadcast_admin_announcement(
                    context.bot,
                    db,
                    admin_user_id=user.id,
                    raw_text=draft.raw_text,
                    bot_data=context.bot_data,
                )
            finally:
                if drafts.get(draft_id) is _PROCESSING_ANNOUNCE_SENTINEL:
                    drafts.pop(draft_id, None)
            loc_info = ""
            if stats.translated_locales:
                loc_info += "\n🌐 <b>Translated:</b> " + ", ".join(
                    f"<code>{html.escape(c)}</code>" for c in stats.translated_locales
                )
            if stats.fallback_locales:
                loc_info += "\n📝 <b>Original text fallback:</b> " + ", ".join(
                    f"<code>{html.escape(c)}</code>" for c in stats.fallback_locales
                )
            await edit_query_message_safe(
                query,
                text=(
                    "📢 <b>Admin Broadcast Processed</b>\n\n"
                    f"• <b>Sent now:</b> {stats.sent}\n"
                    f"• <b>Queued for 09:00 local:</b> {stats.queued}\n"
                    f"• <b>Skipped (24h cooldown):</b> {stats.skipped_cooldown}\n"
                    f"• <b>Blocked/deactivated:</b> {stats.blocked}\n"
                    f"• <b>Failed:</b> {stats.failed}"
                    f"{loc_info}"
                ),
                parse_mode="HTML",
            )
            return
        return

    if action == "prof":
        time_states: dict[int, int] = context.bot_data.setdefault(WEEKLY_TIME_STATES_KEY, {})
        custom_states: dict[int, str] = context.bot_data.setdefault(CUSTOM_PERSONA_STATES_KEY, {})
        if target != "persona_custom":
            custom_states.pop(user.id, None)
        if target == "coach":
            time_states.pop(user.id, None)
            await edit_query_message_safe(
                query,
                text=format_coach_style_menu(active_user, i18n=i18n),
                parse_mode="HTML",
                reply_markup=build_coach_style_keyboard(active_user, i18n=i18n),
            )
            return

        if target.startswith("persona:"):
            slug = target.split(":", 1)[1]
            try:
                chosen = CoachPersona(slug)
            except ValueError:
                return
            if chosen == CoachPersona.CUSTOM:
                return
            time_states.pop(user.id, None)
            updated_user = await db.update_user_coach_settings(user.id, persona=chosen.value)
            await db.clear_coach_messages(user.id)
            await edit_query_message_safe(
                query,
                text=format_coach_style_menu(updated_user, i18n=i18n, switched=True),
                parse_mode="HTML",
                reply_markup=build_coach_style_keyboard(updated_user, i18n=i18n),
            )
            return

        if target == "persona_custom":
            time_states.pop(user.id, None)
            set_ephemeral_state(custom_states, user.id, "profile")
            await edit_query_message_safe(
                query,
                text=i18n.msg("coach_style.custom_prompt_ask"),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                i18n.button("profile_back"), callback_data="prof:coach"
                            )
                        ]
                    ]
                ),
            )
            return

        if target == "toggle_history":
            updated_user = await db.update_user_coach_settings(
                user.id,
                history_feedback_enabled=not active_user.coach_history_feedback_enabled,
            )
            await edit_query_message_safe(
                query,
                text=format_coach_style_menu(updated_user, i18n=i18n),
                parse_mode="HTML",
                reply_markup=build_coach_style_keyboard(updated_user, i18n=i18n),
            )
            return

        if target == "toggle_heni":
            updated_user = await db.update_user_coach_settings(
                user.id,
                life_impact_enabled=not active_user.coach_life_impact_enabled,
            )
            await edit_query_message_safe(
                query,
                text=format_coach_style_menu(updated_user, i18n=i18n),
                parse_mode="HTML",
                reply_markup=build_coach_style_keyboard(updated_user, i18n=i18n),
            )
            return

        if target == "strategy":
            time_states.pop(user.id, None)
            llm_config = await db.get_user_llm_config(user.id)
            if llm_config is None:
                if query.message:
                    await query.message.reply_text(i18n.msg("llm.not_configured"))
                return

            from app.ai.coach import CoachDeps, run_strategy_reality_check
            from app.telegram.handlers import (
                _execute_ai_flow,
                _reply_text_for_flow,
                _scope_gh_client,
            )

            deps = CoachDeps(
                settings=settings,
                llm_config=llm_config,
                db=db,
                gh_client=_scope_gh_client(raw_gh, user.id, i18n.language_code)
                if raw_gh is not None
                else raw_gh,
                telegram_user_id=user.id,
                language=i18n.language_code,
                tz=i18n.tz,
                coach_config=CoachBehaviorConfig.from_user(active_user),
            )

            async def _run_strategy(is_retry: bool) -> None:
                active_deps = deps
                if is_retry:
                    fresh_user = await db.get_user(user.id)
                    fresh_llm = await db.get_user_llm_config(user.id)
                    if fresh_user is None:
                        return
                    fresh_i18n = context.bot_data["i18n"].for_user(
                        fresh_user.language_code,
                        language_name=fresh_user.language_name,
                        iana_timezone=fresh_user.iana_timezone,
                    )
                    if fresh_llm is None:
                        await _reply_text_for_flow(
                            update, context, fresh_i18n.msg("llm.not_configured"), is_retry=True
                        )
                        return
                    active_deps = CoachDeps(
                        settings=settings,
                        llm_config=fresh_llm,
                        db=db,
                        gh_client=_scope_gh_client(raw_gh, user.id, fresh_i18n.language_code)
                        if raw_gh is not None
                        else raw_gh,
                        telegram_user_id=user.id,
                        language=fresh_i18n.language_code,
                        tz=fresh_i18n.tz,
                        coach_config=CoachBehaviorConfig.from_user(fresh_user),
                    )
                reply = await run_strategy_reality_check(active_deps)
                await _reply_text_for_flow(update, context, reply, is_retry=is_retry)

            await _execute_ai_flow(
                update,
                context,
                user_i18n=i18n,
                operation=_run_strategy,
                task_label="strategy_plan",
                error_msg_key="strategy.error",
                log_msg="Error running Strategy & Reality Check",
                dedup_key="strategy_plan",
                progress_text=i18n.msg("strategy.running"),
            )
            return
        if target == "toggle_weekly":
            has_schedule = (
                active_user.weekly_summary_day_of_week is not None
                and active_user.weekly_summary_hour is not None
                and active_user.weekly_summary_minute is not None
            )
            if not has_schedule:
                time_states.pop(user.id, None)
                await edit_query_message_safe(
                    query,
                    text=i18n.msg(
                        "profile.weekly_pick_day",
                        current=html.escape(i18n.msg("profile.weekly_not_set")),
                        timezone=html.escape(i18n.iana_timezone),
                    ),
                    parse_mode="HTML",
                    reply_markup=build_weekly_days_keyboard(i18n),
                )
                return
            updated_user = await db.update_user_weekly_summary(
                user.id,
                enabled=not active_user.weekly_summary_enabled,
            )
            text, kb = await render_profile_message(db, settings, updated_user, i18n)
            await edit_query_message_safe(query, text=text, parse_mode="HTML", reply_markup=kb)
            return

        if target == "schedule":
            time_states.pop(user.id, None)
            schedule = format_weekly_schedule_label(active_user, settings, i18n=i18n)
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
            set_ephemeral_state(time_states, user.id, day_idx)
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

        if target.startswith("whour:"):
            parts = target.split(":")
            if len(parts) != 3:
                return
            try:
                day_idx = int(parts[1])
                hour_val = int(parts[2])
                updated_user = await db.update_user_weekly_summary(
                    user.id,
                    enabled=True,
                    day_of_week=day_idx,
                    hour=hour_val,
                    minute=0,
                )
            except ValueError:
                return
            time_states.pop(user.id, None)
            text, kb = await render_profile_message(db, settings, updated_user, i18n)
            await edit_query_message_safe(query, text=text, parse_mode="HTML", reply_markup=kb)
            return

        if target == "lang_tz":
            time_states.pop(user.id, None)
            if await db.get_user_llm_config(user.id) is None:
                await edit_query_message_safe(query, text=i18n.msg("llm.not_configured"))
                return
            from app.telegram.onboarding import start_locale_reconfiguration

            start_locale_reconfiguration(context, user.id)
            await edit_query_message_safe(
                query,
                text=i18n.msg("profile.lang_tz_prompt"),
                parse_mode="HTML",
            )
            return

        if target == "llm":
            time_states.pop(user.id, None)
            from app.telegram.llm_setup import (
                build_llm_panel_keyboard,
                build_provider_selection_keyboard,
                format_llm_panel_html,
            )

            existing_llm = await db.get_user_llm_config(user.id)
            if existing_llm is None:
                await edit_query_message_safe(
                    query,
                    text="🤖 <b>Configure Your AI Provider (BYOK)</b>\n\nSelect an official cloud provider below:",
                    parse_mode="HTML",
                    reply_markup=build_provider_selection_keyboard(show_back=False),
                )
            else:
                await edit_query_message_safe(
                    query,
                    text=format_llm_panel_html(existing_llm),
                    parse_mode="HTML",
                    reply_markup=build_llm_panel_keyboard(),
                )
            return

        if target == "back":
            time_states.pop(user.id, None)
            text, kb = await render_profile_message(db, settings, active_user, i18n)
            await edit_query_message_safe(query, text=text, parse_mode="HTML", reply_markup=kb)
            return

    if action == "toggle":
        try:
            draft_id = int(target)
        except ValueError:
            await edit_query_message_safe(query, i18n.msg("callbacks.invalid_draft"))
            return
        draft = await db.get_meal_draft(draft_id)
        if not draft or draft.telegram_user_id != user.id or draft.status != "active":
            await edit_query_message_safe(query, i18n.msg("callbacks.draft_expired"))
            return

        new_mode = "grouped" if draft.granularity_mode == "separated" else "separated"
        await db.update_meal_draft(draft_id, granularity_mode=new_mode)
        analysis = MealAnalysisResult.model_validate_json(draft.draft_json)
        text = format_meal_preview(
            analysis,
            granularity_mode=new_mode,
            tz=i18n.tz,
            i18n=i18n,
            show_life_impact=active_user.coach_life_impact_enabled,
        )
        keyboard = build_draft_keyboard(draft_id, new_mode, len(analysis.items) > 1, i18n)
        await edit_query_message_safe(query, text=text, parse_mode="HTML", reply_markup=keyboard)
        return

    if action == "cancel":
        fkey = _finalized_key(user.id, action, target, query)
        if _is_already_finalized(context.bot_data, fkey):
            return
        try:
            draft_id = int(target)
        except ValueError:
            await edit_query_message_safe(query, i18n.msg("callbacks.invalid_draft"))
            return
        draft = await db.get_meal_draft(draft_id)
        if not draft or draft.telegram_user_id != user.id or draft.status != "active":
            await edit_query_message_safe(query, i18n.msg("callbacks.draft_expired"))
            return
        if draft.media_paths:
            _cleanup_media_files(draft.media_paths, settings.media_cache_dir)
        await db.delete_meal_draft(draft_id)
        _mark_finalized(context.bot_data, fkey)
        await edit_query_message_safe(query, i18n.msg("callbacks.cancelled"))
        return

    if action == "save":
        fkey = _finalized_key(user.id, action, target, query)
        if _is_already_finalized(context.bot_data, fkey):
            return
        try:
            draft_id = int(target)
        except ValueError:
            await edit_query_message_safe(query, i18n.msg("callbacks.invalid_draft"))
            return
        in_flight = _get_in_flight_drafts(context.bot_data)
        in_flight.add(draft_id)
        try:
            draft = await db.get_meal_draft(draft_id)
            if not draft or draft.telegram_user_id != user.id or draft.status != "active":
                await edit_query_message_safe(query, i18n.msg("callbacks.draft_expired"))
                return

            analysis = MealAnalysisResult.model_validate_json(draft.draft_json)
            consumed_at = analysis.parsed_consumed_at(datetime.now(i18n.tz))
            nutrition_names: list[str] = []
            hydration_names: list[str] = []

            try:
                if analysis.items:
                    if draft.granularity_mode == "grouped" or len(analysis.items) == 1:
                        payload = build_nutrition_log_payload(
                            food_display_name=analysis.summary_title,
                            meal_type=analysis.meal_type,
                            consumed_at=consumed_at,
                            tz=i18n.tz,
                            calories_kcal=analysis.total_calories_kcal,
                            carbs_grams=analysis.total_carbs_grams,
                            fat_grams=analysis.total_fat_grams,
                            protein_grams=analysis.total_protein_grams,
                            fiber_grams=analysis.total_fiber_grams,
                            sugar_grams=sum(i.sugar_grams for i in analysis.items),
                            sodium_mg=sum(i.sodium_mg for i in analysis.items),
                            saturated_fat_grams=sum(i.saturated_fat_grams for i in analysis.items),
                        )
                        nutrition_names.append(await gh_client.create_nutrition_log(payload))
                    else:
                        for item in analysis.items:
                            payload = build_nutrition_log_payload(
                                food_display_name=item.name,
                                meal_type=analysis.meal_type,
                                consumed_at=consumed_at,
                                tz=i18n.tz,
                                calories_kcal=item.calories_kcal,
                                carbs_grams=item.carbs_grams,
                                fat_grams=item.fat_grams,
                                protein_grams=item.protein_grams,
                                fiber_grams=item.fiber_grams,
                                sugar_grams=item.sugar_grams,
                                sodium_mg=item.sodium_mg,
                                saturated_fat_grams=item.saturated_fat_grams,
                            )
                            nutrition_names.append(await gh_client.create_nutrition_log(payload))

                for h in analysis.hydration:
                    h_payload = build_hydration_log_payload(
                        milliliters=h.milliliters,
                        consumed_at=consumed_at,
                        tz=i18n.tz,
                    )
                    hydration_names.append(await gh_client.create_hydration_log(h_payload))

            except (GoogleHealthAuthError, GoogleHealthAPIError) as exc:
                logger.exception("Failed to save meal draft %s to Google Health", draft_id)
                rollback_note = ""
                if nutrition_names or hydration_names:
                    rollback_ok = await _rollback_created_entries(
                        gh_client, nutrition_names, hydration_names
                    )
                    rollback_note = (
                        i18n.msg("callbacks.rollback_success")
                        if rollback_ok
                        else i18n.msg("callbacks.rollback_failed")
                    )

                if isinstance(exc, GoogleHealthAuthError):
                    auth_error = i18n.msg(f"auth_errors.{exc.error_key}")
                    await _reply_callback_error_safe(
                        context,
                        query,
                        user.id,
                        i18n.msg(
                            "callbacks.save_auth_failed",
                            auth_error=auth_error,
                            rollback_note=rollback_note,
                        ),
                    )
                elif isinstance(exc, GoogleHealthAPIError) and exc.status_code == 403:
                    await _reply_callback_error_safe(
                        context,
                        query,
                        user.id,
                        i18n.msg("callbacks.save_missing_scope"),
                        parse_mode="HTML",
                    )
                else:
                    await _reply_callback_error_safe(
                        context,
                        query,
                        user.id,
                        i18n.msg("callbacks.save_failed", rollback_note=rollback_note),
                    )
                return

            entry_ids: list[int] = []
            if nutrition_names:
                saved_tip = (
                    analysis.coach_tip.strip() if active_user.coach_history_feedback_enabled else ""
                )
                rec = await db.create_logged_entry(
                    draft_id=draft.id,
                    telegram_user_id=user.id,
                    data_type="nutrition-log",
                    resource_names=nutrition_names,
                    summary_text=analysis.summary_title,
                    coach_tip=saved_tip,
                    meal_type=analysis.meal_type.value,
                )
                entry_ids.append(rec.id)
            if hydration_names:
                rec = await db.create_logged_entry(
                    draft_id=draft.id,
                    telegram_user_id=user.id,
                    data_type="hydration-log",
                    resource_names=hydration_names,
                    summary_text=f"Hydration ({analysis.total_hydration_ml:.0f} ml)",
                )
                entry_ids.append(rec.id)

            if draft.media_paths:
                _cleanup_media_files(draft.media_paths, settings.media_cache_dir)
            await db.delete_meal_draft(draft.id)
            _mark_finalized(context.bot_data, fkey)
        finally:
            in_flight.discard(draft_id)

        msg = i18n.msg("meal.saved_header", title=html.escape(analysis.summary_title))
        if analysis.items:
            count = len(nutrition_names)
            key = "meal.saved_nutrition_one" if count == 1 else "meal.saved_nutrition_many"
            msg += i18n.msg(key, calories=f"{analysis.total_calories_kcal:.0f}", count=count)
        if hydration_names:
            msg += "\n" + i18n.msg("meal.saved_hydration", ml=f"{analysis.total_hydration_ml:.0f}")

        try:
            today_totals = await get_today_meal_context(
                gh_client,
                target_date=datetime.now(i18n.tz).date(),
                tz=i18n.tz,
            )
            if today_totals is not None:
                msg += "\n\n" + format_post_save_daily_totals(today_totals, i18n=i18n)
        except Exception as exc:
            logger.debug("Skipping deterministic post-save daily totals: %s", exc)

        reply_markup = build_undo_keyboard(entry_ids, i18n) if entry_ids else None
        edited = await edit_query_message_safe(
            query, text=msg, parse_mode="HTML", reply_markup=reply_markup
        )
        if not edited and getattr(context, "bot", None) is not None:
            try:
                await send_message_safe(
                    context.bot,
                    chat_id=user.id,
                    text=msg,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
            except TelegramError as exc:
                logger.warning("Failed to send fallback save confirmation: %s", exc)
        return

    if action == "undo":
        fkey = _finalized_key(user.id, action, target, query)
        if _is_already_finalized(context.bot_data, fkey):
            return
        entry_ids = [int(x) for x in target.split(",") if x.isascii() and x.isdigit()]
        if not entry_ids:
            await edit_query_message_safe(query, i18n.msg("callbacks.undo_empty"))
            return

        deleted_count = 0
        try:
            for eid in entry_ids:
                entry = await db.get_logged_entry(eid)
                if not entry or entry.telegram_user_id != user.id:
                    continue
                await gh_client.batch_delete(entry.data_type, entry.resource_names)
                await db.delete_logged_entry(eid)
                deleted_count += 1
        except GoogleHealthAuthError as exc:
            await _reply_callback_error_safe(
                context, query, user.id, f"🔐 {i18n.msg(f'auth_errors.{exc.error_key}')}"
            )
            return
        except GoogleHealthAPIError:
            logger.exception("Failed to undo entries %s in Google Health", entry_ids)
            await _reply_callback_error_safe(
                context, query, user.id, i18n.msg("callbacks.undo_failed")
            )
            return

        if deleted_count == 0:
            await edit_query_message_safe(query, i18n.msg("callbacks.undo_expired"))
            return

        _mark_finalized(context.bot_data, fkey)
        await edit_query_message_safe(query, i18n.msg("callbacks.undo_success"))
        return

    if action == "cancel_retry":
        retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")
        cancelled = await retry_queue.cancel_task(target, user.id) if retry_queue else False
        if cancelled:
            await edit_query_message_safe(query, i18n.msg("ai_retry.cancelled"))
        else:
            await edit_query_message_safe(query, i18n.msg("ai_retry.already_finished"))
        return

    if action == "retry_now":
        retry_queue = context.bot_data.get("retry_queue")
        if not retry_queue:
            await edit_query_message_safe(query, i18n.msg("ai_retry.already_finished"))
            return
        status = await retry_queue.execute_task(
            target,
            bot=context.bot,
            job_queue=context.job_queue,
            i18n=i18n,
            manual_trigger=True,
            requester_user_id=user.id,
        )
        if status == "forbidden":
            logger.warning(
                "Blocked unauthorized retry_now attempt (user=%s, task=%s)", user.id, target
            )
            return
        if status == "in_progress":
            return
        if status == "unavailable":
            await edit_query_message_safe(query, i18n.msg("ai_retry.already_finished"))
        return
