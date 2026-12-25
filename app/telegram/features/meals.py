"""Meal logging, barcode scanning, refinement, save/rollback, undo, and Coach chat routing."""

from __future__ import annotations

import asyncio
import html
import logging
import re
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
from app.ai.coach import run_coach_chat
from app.ai.context import format_meal_coach_context
from app.ai.models import IntentKind, MealAnalysisResult
from app.ai.personas import CoachBehaviorConfig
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
from app.db import Database, MealDraftRecord, UserRecord
from app.google_health.client import (
    GoogleHealthAPIError,
    GoogleHealthAuthError,
    GoogleHealthClient,
    ScopedGoogleHealthClient,
)
from app.google_health.models import build_hydration_log_payload, build_nutrition_log_payload
from app.google_health.queries import get_meal_context_bundle, get_today_meal_context
from app.telegram.concurrency import get_user_locks
from app.telegram.deps import (
    I18nLike,
    build_coach_deps,
    effective_chat_id,
    execute_ai_flow,
    get_authorized_and_i18n,
    get_user_llm_config_or_prompt,
    refresh_user_and_i18n,
    scope_gh_client,
)
from app.telegram.formatters import format_meal_preview, format_post_save_daily_totals
from app.telegram.media import cleanup_media_files
from app.telegram.messaging import (
    edit_message_safe,
    edit_query_message_safe,
    reply_callback_error_safe,
    reply_html_safe,
    reply_text_for_flow,
    send_message_safe,
)
from app.telegram.progress import keep_typing
from app.telegram.state import (
    BARCODE_PENDING_KEY,
    BARCODE_PENDING_TTL,
    finalized_key,
    get_in_flight_drafts,
    is_already_finalized,
    mark_finalized,
    pop_ephemeral_state,
    set_ephemeral_state,
)

logger = logging.getLogger(__name__)
_MAX_MEDIA_DOWNLOAD_BYTES = 20 * 1024 * 1024
_BARCODE_CAPTION_RE = re.compile(r"^/barcode(?:@\w+)?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)


def _build_html_link(url: str, label: str) -> str:
    return f'<a href="{html.escape(url, quote=True)}">{html.escape(label)}</a>'


def _extract_barcode_caption(caption: str | None) -> tuple[bool, str]:
    """Return ``(is_barcode_command, trailing_consumption_text)`` for media captions."""
    if not caption:
        return False, ""
    match = _BARCODE_CAPTION_RE.match(caption.strip())
    if not match:
        return False, caption.strip()
    return True, (match.group(1) or "").strip()


def _pop_active_barcode_pending(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> str | None:
    """Pop and return pending /barcode consumption text if it has not expired."""
    pending: dict[int, Any] = context.bot_data.setdefault(BARCODE_PENDING_KEY, {})
    return pop_ephemeral_state(pending, user_id)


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


async def _download_media_bytes(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    media_obj: Any,
    i18n: I18nLike,
    user_id: int,
    error_key: str,
) -> bytes | None:
    """Validate media size and download bytes from Telegram while keeping typing active."""
    assert update.message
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


async def _refresh_for_retry(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    user_id: int,
    user: UserRecord,
    i18n: I18nLike,
    llm_config: UserLLMConfig,
    is_retry: bool,
) -> tuple[UserRecord, I18nLike, UserLLMConfig] | None:
    """Re-fetch user, locale view, and BYOK LLM config on background retry runs."""
    if not is_retry:
        return user, i18n, llm_config
    ref = await refresh_user_and_i18n(context, user_id)
    if ref is None:
        return None
    active_user, active_i18n = ref
    active_llm = await db.get_user_llm_config(user_id)
    if active_llm is None:
        await reply_text_for_flow(
            update, context, active_i18n.msg("llm.not_configured"), is_retry=True
        )
        return None
    return active_user, active_i18n, active_llm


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
        today_summary, recent_7d_nutrition = await get_meal_context_bundle(
            gh_client, target_date=target_date, tz=i18n.tz, include_7d_history=True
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
    assert update.message and update.effective_chat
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


async def _send_new_draft_preview(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    i18n: I18nLike,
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
    sent = await _send_draft_preview_safe(
        update=update,
        context=context,
        preview_text=preview_text,
        keyboard=keyboard,
        is_retry=is_retry,
    )
    if sent and getattr(sent, "message_id", None) is not None:
        await db.update_meal_draft(draft.id, preview_message_id=sent.message_id)


async def _analyze_and_send_meal_draft(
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


async def _refine_existing_draft(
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
    assert update.message and update.effective_chat and update.effective_user
    in_flight = get_in_flight_drafts(context.bot_data)
    in_flight.add(draft_id)
    try:
        refreshed = await _refresh_for_retry(
            update, context, db, user.telegram_user_id, user, i18n, llm_config, is_retry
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


async def cmd_barcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /barcode by placing the user in a short-lived awaiting-photo state."""
    auth = await get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.effective_user:
        return
    user_id = update.effective_user.id
    consumption_text = " ".join(context.args).strip() if context.args else ""
    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        _, i18n = refreshed
        pending: dict[int, Any] = context.bot_data.setdefault(BARCODE_PENDING_KEY, {})
        set_ephemeral_state(pending, user_id, consumption_text, ttl=BARCODE_PENDING_TTL)
    await update.message.reply_text(i18n.msg("barcode.awaiting_photo"))


async def _process_barcode_photo(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    user: UserRecord,
    i18n: I18nLike,
    raw_bytes: bytes,
    consumption_text: str,
) -> None:
    """Decode barcode locally, query Open Food Facts, and open a meal draft or contribution hint."""
    assert update.message
    bot = getattr(context, "bot", None)
    chat_id = effective_chat_id(update)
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
        await reply_html_safe(
            update.message,
            i18n.msg(
                "barcode.not_found",
                barcode=html.escape(barcode),
                product_link=_build_html_link(
                    lookup.product_url, i18n.msg("barcode.link_open_product")
                ),
                contribute_link=_build_html_link(
                    lookup.contribute_url, i18n.msg("barcode.link_how_to_contribute")
                ),
            ),
            disable_web_page_preview=True,
        )
        return

    if lookup.status == BarcodeLookupStatus.INCOMPLETE_NUTRITION:
        await reply_html_safe(
            update.message,
            i18n.msg(
                "barcode.incomplete_nutrition",
                barcode=html.escape(barcode),
                product_name=html.escape(lookup.product_name or barcode),
                product_link=_build_html_link(
                    lookup.product_url, i18n.msg("barcode.link_edit_product")
                ),
                contribute_link=_build_html_link(
                    lookup.contribute_url, i18n.msg("barcode.link_how_to_contribute")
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
        llm_config = await get_user_llm_config_or_prompt(update, context, user_id, i18n)
        if llm_config is None:
            return

        async def _run_barcode_scaling(is_retry: bool) -> None:
            ref = await _refresh_for_retry(
                update, context, db, user_id, user, i18n, llm_config, is_retry
            )
            if ref is None:
                return
            active_user, active_i18n, active_llm = ref
            await _analyze_and_send_meal_draft(
                update=update,
                context=context,
                settings=settings,
                db=db,
                active_user=active_user,
                active_i18n=active_i18n,
                active_llm=active_llm,
                now_local=now_local,
                caption_or_text=product_context,
                is_retry=is_retry,
            )

        await execute_ai_flow(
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


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle meal photos by optimizing the image in memory and creating a draft."""
    settings: Settings = context.bot_data["settings"]
    auth = await get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.message.photo or not update.effective_user:
        return
    db: Database = context.bot_data["db"]
    user_id = update.effective_user.id
    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
        raw_bytes = await _download_media_bytes(
            update=update,
            context=context,
            media_obj=update.message.photo[-1],
            i18n=i18n,
            user_id=user_id,
            error_key="errors.analyze_photo",
        )
        if raw_bytes is None:
            return

        is_barcode_cmd, caption_text = _extract_barcode_caption(update.message.caption)
        pending_text = _pop_active_barcode_pending(context, user_id)
        if is_barcode_cmd or pending_text is not None:
            combined = " ".join(part for part in (pending_text, caption_text) if part).strip()
            await _process_barcode_photo(
                update=update,
                context=context,
                settings=settings,
                db=db,
                user=user,
                i18n=i18n,
                raw_bytes=raw_bytes,
                consumption_text=combined,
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
        llm_config = await get_user_llm_config_or_prompt(update, context, user_id, i18n)
        if llm_config is None:
            return

        async def _run_photo(is_retry: bool) -> None:
            ref = await _refresh_for_retry(
                update, context, db, user_id, user, i18n, llm_config, is_retry
            )
            if ref is None:
                return
            active_user, active_i18n, active_llm = ref
            await _analyze_and_send_meal_draft(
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


async def handle_image_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle uncompressed image documents when sent for /barcode scanning."""
    settings: Settings = context.bot_data["settings"]
    auth = await get_authorized_and_i18n(update, context)
    if (
        auth is None
        or not update.message
        or not update.message.document
        or not update.effective_user
    ):
        return
    user_id = update.effective_user.id
    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
        is_barcode_cmd, caption_text = _extract_barcode_caption(update.message.caption)
        pending_text = _pop_active_barcode_pending(context, user_id)
        if not is_barcode_cmd and pending_text is None:
            return
        raw_bytes = await _download_media_bytes(
            update=update,
            context=context,
            media_obj=update.message.document,
            i18n=i18n,
            user_id=user_id,
            error_key="errors.invalid_image",
        )
        if raw_bytes is None:
            return
        combined = " ".join(part for part in (pending_text, caption_text) if part).strip()
        await _process_barcode_photo(
            update=update,
            context=context,
            settings=settings,
            db=context.bot_data["db"],
            user=user,
            i18n=i18n,
            raw_bytes=raw_bytes,
            consumption_text=combined,
        )


async def handle_meal_or_coach_input(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    user: UserRecord,
    i18n: I18nLike,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    task_prefix: str,
    error_msg_key: str,
    log_label: str,
) -> None:
    """Shared routing for free-form text or audio: refine draft, log meal, or Coach chat."""
    user_id = user.telegram_user_id
    now_local = datetime.now(i18n.tz)
    llm_config = await get_user_llm_config_or_prompt(update, context, user_id, i18n)
    if llm_config is None:
        return

    active_draft = await db.get_active_meal_draft(user_id)
    if active_draft:
        await execute_ai_flow(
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
                audio_bytes=audio_bytes,
                audio_media_type=audio_media_type,
                now_local=now_local,
                is_retry=is_retry,
            ),
            task_label=f"refine_{task_prefix}",
            error_msg_key="errors.refine_draft",
            log_msg=f"Error refining draft via {task_prefix}",
            draft_id=active_draft.id,
        )
        return

    resolved_intent: IntentKind | None = None

    async def _run_routed(is_retry: bool) -> None:
        nonlocal resolved_intent
        ref = await _refresh_for_retry(
            update, context, db, user_id, user, i18n, llm_config, is_retry
        )
        if ref is None:
            return
        active_user, active_i18n, active_llm = ref
        if resolved_intent is None:
            route = await classify_intent(
                active_llm,
                text=text,
                audio_bytes=audio_bytes,
                audio_media_type=audio_media_type,
            )
            resolved_intent = route.intent
            logger.info(
                "[%s_message] Routed intent=%s (user=%s)", task_prefix, resolved_intent, user_id
            )
        if resolved_intent == IntentKind.LOG_ENTRY:
            await _analyze_and_send_meal_draft(
                update=update,
                context=context,
                settings=settings,
                db=db,
                active_user=active_user,
                active_i18n=active_i18n,
                active_llm=active_llm,
                now_local=now_local,
                caption_or_text=text,
                audio_bytes=audio_bytes,
                audio_media_type=audio_media_type,
                is_retry=is_retry,
            )
            return

        deps = build_coach_deps(context, active_user, active_llm, active_i18n)
        reply = await run_coach_chat(
            deps,
            text=text,
            audio_bytes=audio_bytes,
            audio_media_type=audio_media_type,
        )
        await reply_text_for_flow(update, context, reply, is_retry=is_retry)

    await execute_ai_flow(
        update,
        context,
        user_i18n=i18n,
        operation=_run_routed,
        task_label=f"{task_prefix}_message",
        error_msg_key=error_msg_key,
        log_msg=log_label,
    )


async def handle_voice_or_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle voice/audio messages by refining an active draft, logging a meal, or Coach chat."""
    settings: Settings = context.bot_data["settings"]
    auth = await get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.effective_user:
        return
    voice = update.message.voice or update.message.audio
    if not voice:
        return
    user_id = update.effective_user.id
    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
        llm_config = await get_user_llm_config_or_prompt(update, context, user_id, i18n)
        if llm_config is None:
            return
        audio_bytes = await _download_media_bytes(
            update=update,
            context=context,
            media_obj=voice,
            i18n=i18n,
            user_id=user_id,
            error_key="errors.process_audio",
        )
        if audio_bytes is None:
            return
        await handle_meal_or_coach_input(
            update=update,
            context=context,
            settings=settings,
            db=context.bot_data["db"],
            user=user,
            i18n=i18n,
            audio_bytes=audio_bytes,
            audio_media_type=voice.mime_type or "audio/ogg",
            task_prefix="audio",
            error_msg_key="errors.process_audio",
            log_label="Error processing voice/audio message",
        )


async def _load_active_owned_draft(
    db: Database,
    query: Any,
    target: str,
    user_id: int,
    i18n: I18nLike,
) -> MealDraftRecord | None:
    """Parse draft ID, verify ownership and active status, or edit query with error notice."""
    try:
        draft_id = int(target)
    except ValueError:
        await edit_query_message_safe(query, i18n.msg("callbacks.invalid_draft"))
        return None
    draft = await db.get_meal_draft(draft_id)
    if not draft or draft.telegram_user_id != user_id or draft.status != "active":
        await edit_query_message_safe(query, i18n.msg("callbacks.draft_expired"))
        return None
    return draft


async def _rollback_created_entries(
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient,
    nutrition_names: list[str],
    hydration_names: list[str],
) -> bool:
    """Best-effort rollback of already-created Google Health entries after a partial save failure."""
    rollback_ok = True
    for data_type, names in (
        ("nutrition-log", nutrition_names),
        ("hydration-log", hydration_names),
    ):
        if not names:
            continue
        try:
            await gh_client.batch_delete(data_type, names)
        except Exception:
            logger.exception(
                "Failed to roll back %s entries during partial save failure", data_type
            )
            rollback_ok = False
    return rollback_ok


async def handle_meal_callback(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    action: str,
    target: str,
    active_user: UserRecord,
    settings: Settings,
    db: Database,
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient,
    i18n: I18nLike,
) -> None:
    """Handle meal draft callbacks (``toggle``, ``cancel``, ``save``) and post-save ``undo``."""
    user_id = active_user.telegram_user_id

    if action == "toggle":
        draft = await _load_active_owned_draft(db, query, target, user_id, i18n)
        if draft is None:
            return
        new_mode = "grouped" if draft.granularity_mode == "separated" else "separated"
        await db.update_meal_draft(draft.id, granularity_mode=new_mode)
        analysis = MealAnalysisResult.model_validate_json(draft.draft_json)
        text = format_meal_preview(
            analysis,
            granularity_mode=new_mode,
            tz=i18n.tz,
            i18n=i18n,
            show_life_impact=active_user.coach_life_impact_enabled,
        )
        keyboard = build_draft_keyboard(draft.id, new_mode, len(analysis.items) > 1, i18n)
        await edit_query_message_safe(query, text=text, parse_mode="HTML", reply_markup=keyboard)
        return

    if action == "cancel":
        fkey = finalized_key(user_id, action, target, query)
        if is_already_finalized(context.bot_data, fkey):
            return
        draft = await _load_active_owned_draft(db, query, target, user_id, i18n)
        if draft is None:
            return
        if draft.media_paths:
            cleanup_media_files(draft.media_paths, settings.media_cache_dir)
        await db.delete_meal_draft(draft.id)
        mark_finalized(context.bot_data, fkey)
        await edit_query_message_safe(query, i18n.msg("callbacks.cancelled"))
        return

    if action == "save":
        fkey = finalized_key(user_id, action, target, query)
        if is_already_finalized(context.bot_data, fkey):
            return
        try:
            draft_id = int(target)
        except ValueError:
            await edit_query_message_safe(query, i18n.msg("callbacks.invalid_draft"))
            return
        in_flight = get_in_flight_drafts(context.bot_data)
        in_flight.add(draft_id)
        try:
            draft = await _load_active_owned_draft(db, query, target, user_id, i18n)
            if draft is None:
                return
            analysis = MealAnalysisResult.model_validate_json(draft.draft_json)
            if analysis.is_empty:
                await edit_query_message_safe(query, i18n.msg("callbacks.empty_draft"))
                return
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
                    await reply_callback_error_safe(
                        context,
                        query,
                        user_id,
                        i18n.msg(
                            "callbacks.save_auth_failed",
                            auth_error=i18n.msg(f"auth_errors.{exc.error_key}"),
                            rollback_note=rollback_note,
                        ),
                    )
                elif isinstance(exc, GoogleHealthAPIError) and exc.status_code == 403:
                    await reply_callback_error_safe(
                        context,
                        query,
                        user_id,
                        i18n.msg("callbacks.save_missing_scope", rollback_note=rollback_note),
                        parse_mode="HTML",
                    )
                else:
                    await reply_callback_error_safe(
                        context,
                        query,
                        user_id,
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
                    telegram_user_id=user_id,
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
                    telegram_user_id=user_id,
                    data_type="hydration-log",
                    resource_names=hydration_names,
                    summary_text=f"Hydration ({analysis.total_hydration_ml:.0f} ml)",
                )
                entry_ids.append(rec.id)

            if draft.media_paths:
                cleanup_media_files(draft.media_paths, settings.media_cache_dir)
            await db.delete_meal_draft(draft.id)
            mark_finalized(context.bot_data, fkey)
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
                gh_client, target_date=datetime.now(i18n.tz).date(), tz=i18n.tz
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
                    chat_id=user_id,
                    text=msg,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
            except TelegramError as exc:
                logger.warning("Failed to send fallback save confirmation: %s", exc)
        return

    if action == "undo":
        fkey = finalized_key(user_id, action, target, query)
        if is_already_finalized(context.bot_data, fkey):
            return
        entry_ids = [int(x) for x in target.split(",") if x.isascii() and x.isdigit()]
        if not entry_ids:
            await edit_query_message_safe(query, i18n.msg("callbacks.undo_empty"))
            return

        deleted_count = 0
        try:
            for eid in entry_ids:
                entry = await db.get_logged_entry(eid)
                if not entry or entry.telegram_user_id != user_id:
                    continue
                await gh_client.batch_delete(entry.data_type, entry.resource_names)
                await db.delete_logged_entry(eid)
                deleted_count += 1
        except GoogleHealthAuthError as exc:
            await reply_callback_error_safe(
                context, query, user_id, f"🔐 {i18n.msg(f'auth_errors.{exc.error_key}')}"
            )
            return
        except GoogleHealthAPIError:
            logger.exception("Failed to undo entries %s in Google Health", entry_ids)
            await reply_callback_error_safe(
                context, query, user_id, i18n.msg("callbacks.undo_failed")
            )
            return

        if deleted_count == 0:
            await edit_query_message_safe(query, i18n.msg("callbacks.undo_expired"))
            return

        mark_finalized(context.bot_data, fkey)
        await edit_query_message_safe(query, i18n.msg("callbacks.undo_success"))
