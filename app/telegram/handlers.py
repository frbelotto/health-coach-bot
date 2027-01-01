"""Message router for /cancel, free-form text/voice intake, intent routing, and Coach dispatch."""

import logging
from datetime import datetime

from telegram import Update
from telegram.ext import ContextTypes

from app.ai.coach import run_coach_chat
from app.ai.models import IntentKind
from app.ai.router import classify_intent
from app.config import Settings
from app.db import Database, MealDraftRecord, UserRecord
from app.i18n.service import I18nLike
from app.telegram.deps import (
    authorized_user_context,
    build_coach_deps,
    effective_chat_id,
    execute_ai_flow,
    get_user_llm_config_or_prompt,
    refresh_for_retry,
)
from app.telegram.features.account import build_start_welcome_html
from app.telegram.features.admin_announce import handle_announce_text_capture
from app.telegram.features.barcode import (
    extract_barcode_caption,
    pop_active_barcode_pending,
    process_barcode_photo,
)
from app.telegram.features.feedback import handle_feedback_text_capture
from app.telegram.features.meals import (
    analyze_and_send_meal_draft,
    download_media_bytes,
    handle_meal_photo,
    refine_existing_draft,
)
from app.telegram.features.profile import handle_profile_text_capture
from app.telegram.messaging import reply_html_safe, reply_text_for_flow
from app.telegram.state import cancel_active_user_state

logger = logging.getLogger(__name__)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel any active ephemeral text-input setup flow for the authenticated user."""
    if not update.message:
        return
    async with authorized_user_context(update, context) as auth:
        if auth is None:
            return
        user, i18n = auth
        uid = user.telegram_user_id
        cancelled = cancel_active_user_state(context.bot_data, uid)
        if not cancelled:
            await update.message.reply_text(i18n.msg("cancel.nothing_active"))
            return
        db: Database = context.bot_data["db"]
        for flow, payload in cancelled:
            if flow == "custom_persona":
                await update.message.reply_text(i18n.msg("coach_style.custom_cancelled"))
                if payload == "onboarding":
                    await reply_html_safe(
                        update.message, await build_start_welcome_html(db, i18n, uid)
                    )
            elif flow == "admin_announce":
                await update.message.reply_text("❌ Admin broadcast input cancelled.")
            elif flow == "feedback":
                await update.message.reply_text(i18n.msg("feedback.cancelled"))
            elif flow == "weekly_time":
                await update.message.reply_text(i18n.msg("profile.weekly_time_cancelled"))
            elif flow == "barcode":
                await update.message.reply_text("❌ Barcode scan cancelled.")
            elif flow == "llm_setup":
                await update.message.reply_text("❌ AI provider setup cancelled. Run /llm anytime.")


async def _resolve_draft_for_refinement(
    *,
    update: Update,
    db: Database,
    user_id: int,
    auto_refine_minutes: int,
) -> MealDraftRecord | None:
    """Resolve an active meal draft via explicit reply-to-preview or the recent auto-refine window."""
    replied_msg = getattr(update.message, "reply_to_message", None)
    replied_msg_id = getattr(replied_msg, "message_id", None)
    chat_id = effective_chat_id(update)
    if (
        isinstance(replied_msg_id, int)
        and not isinstance(replied_msg_id, bool)
        and chat_id is not None
    ):
        replied_draft = await db.get_active_meal_draft_by_preview_message(
            user_id, chat_id, replied_msg_id
        )
        if replied_draft is not None:
            return replied_draft
    return await db.get_active_meal_draft(user_id, max_age_minutes=auto_refine_minutes)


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

    active_draft = await _resolve_draft_for_refinement(
        update=update,
        db=db,
        user_id=user_id,
        auto_refine_minutes=settings.draft_auto_refine_minutes,
    )
    if active_draft:
        await execute_ai_flow(
            update,
            context,
            user_i18n=i18n,
            operation=lambda is_retry: refine_existing_draft(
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
            await analyze_and_send_meal_draft(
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


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route incoming photos to barcode scanning or meal photo analysis under the user lock."""
    settings: Settings = context.bot_data["settings"]
    if not update.message or not update.message.photo or not update.effective_user:
        return
    db: Database = context.bot_data["db"]
    async with authorized_user_context(update, context) as auth:
        if auth is None:
            return
        user, i18n = auth
        user_id = user.telegram_user_id
        raw_bytes = await download_media_bytes(
            update=update,
            context=context,
            media_obj=update.message.photo[-1],
            i18n=i18n,
            user_id=user_id,
            error_key="errors.analyze_photo",
        )
        if raw_bytes is None:
            return
        is_barcode_cmd, caption_text = extract_barcode_caption(update.message.caption)
        pending_text = pop_active_barcode_pending(context, user_id)
        if is_barcode_cmd or pending_text is not None:
            combined = " ".join(part for part in (pending_text, caption_text) if part).strip()
            await process_barcode_photo(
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
        await handle_meal_photo(
            update=update,
            context=context,
            settings=settings,
            db=db,
            user=user,
            i18n=i18n,
            raw_bytes=raw_bytes,
        )


async def handle_voice_or_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle voice/audio messages by refining an active draft, logging a meal, or Coach chat."""
    settings: Settings = context.bot_data["settings"]
    if not update.message or not update.effective_user:
        return
    voice = update.message.voice or update.message.audio
    if not voice:
        return
    async with authorized_user_context(update, context) as auth:
        if auth is None:
            return
        user, i18n = auth
        user_id = user.telegram_user_id
        audio_bytes = await download_media_bytes(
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


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route free-form text messages to active capture flows, draft refinement, or Coach chat."""
    settings: Settings = context.bot_data["settings"]
    if not update.message or not update.message.text or not update.effective_user:
        return

    text = update.message.text.strip()
    if not text:
        return

    async with authorized_user_context(update, context) as auth:
        if auth is None:
            return
        user, i18n = auth
        db: Database = context.bot_data["db"]

        if await handle_announce_text_capture(
            update=update,
            context=context,
            settings=settings,
            db=db,
            user=user,
            text=text,
        ):
            return

        if await handle_feedback_text_capture(
            update=update,
            context=context,
            db=db,
            user=user,
            i18n=i18n,
            text=text,
        ):
            return

        if await handle_profile_text_capture(
            update=update,
            context=context,
            db=db,
            user=user,
            i18n=i18n,
            text=text,
        ):
            return

        await handle_meal_or_coach_input(
            update=update,
            context=context,
            settings=settings,
            db=db,
            user=user,
            i18n=i18n,
            text=text,
            task_prefix="text",
            error_msg_key="errors.process_text",
            log_label="Error processing text message",
        )
