"""Meal analysis, draft preview/refinement pipelines, keyboards, and photo handling."""

import asyncio
import logging
from datetime import datetime
from typing import Any

from PIL import Image, UnidentifiedImageError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from app.ai.analyzer import (
    analyze_new_meal,
    optimize_image_bytes,
    refine_meal,
)
from app.ai.context import compact_7d_nutrition_history, format_meal_coach_context
from app.ai.models import MealAnalysisResult
from app.ai.personas import CoachBehaviorConfig
from app.config import Settings
from app.db import Database, UserRecord
from app.google_health.client import GoogleHealthClient
from app.google_health.queries import get_meal_context_bundle, get_today_meal_context
from app.i18n.service import I18nLike
from app.llm_types import UserLLMConfig
from app.telegram.deps import (
    effective_chat_id,
    execute_ai_flow,
    get_user_llm_config_or_prompt,
    refresh_for_retry,
    scope_gh_client,
)
from app.telegram.formatters import format_meal_preview
from app.telegram.messaging import (
    edit_message_safe,
    reply_html_safe,
    reply_text_for_flow,
    send_message_safe,
)
from app.telegram.progress import keep_typing
from app.telegram.state import get_in_flight_drafts

logger = logging.getLogger(__name__)
_MAX_MEDIA_DOWNLOAD_BYTES = 20 * 1024 * 1024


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


async def download_media_bytes(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    media_obj: Any,
    i18n: I18nLike,
    user_id: int,
    error_key: str,
) -> bytes | None:
    """Validate media size and download bytes from Telegram while keeping typing active."""
    if update.message is None:
        return None
    file_size = getattr(media_obj, "file_size", None)
    if isinstance(file_size, int) and file_size > _MAX_MEDIA_DOWNLOAD_BYTES:
        await update.message.reply_text(i18n.msg("errors.media_too_large"))
        return None
    bot = getattr(context, "bot", None)
    chat_id = effective_chat_id(update)
    try:
        async with keep_typing(bot, chat_id, chat=update.message.chat):
            tg_file = await media_obj.get_file()
            return bytes(await tg_file.download_as_bytearray())
    except TelegramError as exc:
        logger.warning("Failed to download Telegram media for user=%s: %s", user_id, exc)
        await update.message.reply_text(i18n.msg(error_key))
        return None


async def _build_meal_context(
    context: ContextTypes.DEFAULT_TYPE,
    user: UserRecord,
    i18n: I18nLike,
) -> str | None:
    """Fetch local profile, today's totals, and optional 7-day meal/tip memory non-blockingly."""
    db: Database = context.bot_data["db"]
    raw_gh: GoogleHealthClient | None = context.bot_data.get("gh_client")
    gh_client = (
        scope_gh_client(raw_gh, user.telegram_user_id, i18n.language_code)
        if raw_gh is not None
        else None
    )
    profile = await db.get_user_profile(user.telegram_user_id)
    include_history = bool(user.coach_history_feedback_enabled)
    target_date = datetime.now(i18n.tz).date()
    if gh_client is None:
        today_summary, recent_7d_nutrition = None, None
    elif include_history:
        today_summary, recent_7d_meals = await get_meal_context_bundle(
            gh_client, target_date=target_date, tz=i18n.tz, include_7d_history=True
        )
        recent_7d_nutrition = (
            compact_7d_nutrition_history(recent_7d_meals, target_date=target_date) or None
            if recent_7d_meals
            else None
        )
    else:
        today_summary = await get_today_meal_context(gh_client, target_date=target_date, tz=i18n.tz)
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


async def _send_draft_preview_safe(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    preview_text: str,
    keyboard: InlineKeyboardMarkup,
    is_retry: bool,
) -> Any:
    """Deliver a meal draft preview HTML message safely for both initial and retry flows."""
    if update.message is None or update.effective_chat is None:
        raise RuntimeError("Missing Telegram message or chat for meal draft preview.")
    bot = getattr(context, "bot", None)
    if is_retry and bot is not None:
        return await send_message_safe(
            bot,
            chat_id=update.effective_chat.id,
            text=preview_text,
            parse_mode="HTML",
            reply_to_message_id=getattr(update.message, "message_id", None),
            reply_markup=keyboard,
        )
    try:
        return await reply_html_safe(update.message, preview_text, reply_markup=keyboard)
    except BadRequest as exc:
        if bot is not None:
            logger.debug("reply_html failed for draft preview (%s); sending directly", exc)
            return await send_message_safe(
                bot,
                chat_id=update.effective_chat.id,
                text=preview_text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
        raise


async def send_new_draft_preview(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    i18n: I18nLike,
    analysis: MealAnalysisResult,
    history_json: str,
    show_life_impact: bool = False,
    is_retry: bool = False,
) -> None:
    """Create a meal draft row and send its inline preview message."""
    if not (update.message and update.effective_user and update.effective_chat):
        raise RuntimeError("Missing Telegram update context for new meal draft.")
    granularity = analysis.recommended_granularity
    draft = await db.create_meal_draft(
        telegram_user_id=update.effective_user.id,
        chat_id=update.effective_chat.id,
        granularity_mode=granularity,
        draft_json=analysis.model_dump_json(),
        message_history_json=history_json,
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
    sent = await _send_draft_preview_safe(
        update=update,
        context=context,
        preview_text=preview_text,
        keyboard=keyboard,
        is_retry=is_retry,
    )
    if sent and getattr(sent, "message_id", None) is not None:
        await db.update_meal_draft(draft.id, preview_message_id=sent.message_id)


async def analyze_and_send_meal_draft(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    active_user: UserRecord,
    active_i18n: I18nLike,
    active_llm: UserLLMConfig,
    now_local: datetime,
    caption_or_text: str | None = None,
    image_bytes: bytes | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    is_retry: bool = False,
    flow_name_override: str | None = None,
) -> None:
    """Shared pipeline: build meal context -> analyze_new_meal -> create/send draft preview."""
    active_coach = CoachBehaviorConfig.from_user(active_user)
    meal_context = await _build_meal_context(context, active_user, active_i18n)
    analysis, history_json = await analyze_new_meal(
        active_llm,
        now_local=now_local,
        caption_or_text=caption_or_text,
        image_bytes=image_bytes,
        audio_bytes=audio_bytes,
        audio_media_type=audio_media_type,
        language=active_i18n.language_code,
        iana_timezone=active_i18n.iana_timezone,
        user_profile_context=meal_context,
        coach_config=active_coach,
        flow_name_override=flow_name_override,
    )
    await send_new_draft_preview(
        update=update,
        context=context,
        settings=settings,
        db=db,
        i18n=active_i18n,
        analysis=analysis,
        history_json=history_json,
        show_life_impact=active_coach.life_impact_enabled,
        is_retry=is_retry,
    )


async def refine_existing_draft(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    llm_config: UserLLMConfig,
    db: Database,
    user: UserRecord,
    i18n: I18nLike,
    draft_id: int,
    refinement_text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    now_local: datetime | None = None,
    is_retry: bool = False,
) -> str | None:
    """Refine an active meal draft in place and refresh its Telegram preview message."""
    if not (update.message and update.effective_chat and update.effective_user):
        return "draft_inactive"
    in_flight = get_in_flight_drafts(context.bot_data)
    in_flight.add(draft_id)
    try:
        refreshed = await refresh_for_retry(
            update,
            context,
            user=user,
            i18n=i18n,
            llm_config=llm_config,
            is_retry=is_retry,
            db=db,
        )
        if refreshed is None:
            return "draft_inactive"
        user, i18n, llm_config = refreshed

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
                await reply_text_for_flow(
                    update, context, i18n.msg("meal.preview_updated"), is_retry=is_retry
                )
                return None

        sent = await _send_draft_preview_safe(
            update=update,
            context=context,
            preview_text=preview_text,
            keyboard=keyboard,
            is_retry=is_retry,
        )
        if sent and getattr(sent, "message_id", None) is not None:
            await db.update_meal_draft(draft.id, preview_message_id=sent.message_id)
        return None
    finally:
        in_flight.discard(draft_id)


async def handle_meal_photo(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    user: UserRecord,
    i18n: I18nLike,
    raw_bytes: bytes,
) -> None:
    """Optimize a meal photo in memory and analyze it into a new meal draft."""
    if update.message is None:
        return
    user_id = user.telegram_user_id
    try:
        optimized = await asyncio.to_thread(optimize_image_bytes, raw_bytes)
    except UnidentifiedImageError, OSError, Image.DecompressionBombError:
        logger.warning("Invalid or unreadable meal photo uploaded by user=%s", user_id)
        await update.message.reply_text(i18n.msg("errors.invalid_image"))
        return
    now_local = datetime.now(i18n.tz)
    caption = update.message.caption
    llm_config = await get_user_llm_config_or_prompt(update, context, user_id, i18n)
    if llm_config is None:
        return

    async def _run_photo(is_retry: bool) -> None:
        ref = await refresh_for_retry(
            update,
            context,
            user=user,
            i18n=i18n,
            llm_config=llm_config,
            is_retry=is_retry,
            db=db,
        )
        if ref is None:
            return
        active_user, active_i18n, active_llm = ref
        await analyze_and_send_meal_draft(
            update=update,
            context=context,
            settings=settings,
            db=db,
            active_user=active_user,
            active_i18n=active_i18n,
            active_llm=active_llm,
            now_local=now_local,
            caption_or_text=caption,
            image_bytes=optimized,
            is_retry=is_retry,
        )

    await execute_ai_flow(
        update,
        context,
        user_i18n=i18n,
        operation=_run_photo,
        task_label="photo_meal",
        error_msg_key="errors.analyze_photo",
        log_msg="Error analyzing meal photo",
    )
