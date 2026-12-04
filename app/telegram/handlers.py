from __future__ import annotations

import html
import logging
import os
import uuid
from datetime import datetime
from pathlib import Path

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

from app.ai.analyzer import analyze_new_meal, optimize_image_bytes, refine_meal
from app.ai.coach import (
    CoachDeps,
    generate_weekly_summary_text,
    localize_profile_message,
    resolve_user_language,
    run_coach_chat,
    translate_profile_fields,
)
from app.ai.models import IntentKind, MealAnalysisResult
from app.ai.router import classify_intent
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAPIError, GoogleHealthAuthError, GoogleHealthClient
from app.google_health.queries import get_daily_summary
from app.oauth_server import build_authorization_url, exchange_code_for_tokens
from app.telegram.callbacks import build_draft_keyboard
from app.telegram.formatters import format_daily_summary, format_meal_preview, format_profile

logger = logging.getLogger(__name__)


def _is_authorized(update: Update, settings: Settings) -> bool:
    user = update.effective_user
    if not user:
        return False
    if settings.allowed_telegram_user_id <= 0:
        return False
    return user.id == settings.allowed_telegram_user_id


def _get_deps(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> CoachDeps:
    return CoachDeps(
        settings=context.bot_data["settings"],
        db=context.bot_data["db"],
        gh_client=context.bot_data["gh_client"],
        telegram_user_id=user_id,
    )


def _restrict_path_permissions(path: Path, mode: int) -> None:
    """Restrict filesystem permissions on POSIX hosts; ignore errors on unsupported filesystems."""
    if os.name != "posix":
        return
    try:
        os.chmod(path, mode)
    except OSError as exc:
        logger.warning("Could not apply permissions %o to %s: %s", mode, path, exc)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start by showing connection status, usage tips, and available commands."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    db: Database = context.bot_data["db"]
    tokens = await db.get_oauth_tokens()
    status = "✅ Connected to Google Health" if tokens else "⚠️ Not connected yet (use /auth)"

    await update.message.reply_html(
        "👋 <b>Mini Health Coach is active!</b>\n\n"
        f"Status: {status}\n\n"
        "<b>How to use:</b>\n"
        "• 📸 Send a <b>meal photo</b> (with or without caption) to estimate calories and macros.\n"
        "• 🎙️ Or send <b>text/voice</b> describing what you ate or drank.\n"
        "• 💬 Ask anything about your health, sleep, workouts, or nutrition.\n\n"
        "<b>Useful commands:</b>\n"
        "/today — Instant summary for today (no AI quota used)\n"
        "/summary — Weekly Coach analysis\n"
        "/profile — View or clear your optional profile\n"
        "/language — View or change the AI response language\n"
        "/auth — Connect or renew Google Health access"
    )


async def cmd_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /auth by sending Tailscale and direct Google OAuth links."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    db: Database = context.bot_data["db"]
    base = settings.public_base_url.rstrip("/")
    local_start = f"{base}/oauth/start"
    google_url = await build_authorization_url(settings, db)

    await update.message.reply_html(
        "🔐 <b>Connect / Renew Google Health</b>\n\n"
        f"1️⃣ If you are using Tailscale Serve, tap here:\n<a href=\"{html.escape(local_start)}\">Authorize via Tailscale</a>\n\n"
        f"2️⃣ Or open the Google link directly:\n<a href=\"{html.escape(google_url)}\">Authorize with Google</a>\n\n"
        "<i>If your browser cannot reach the local callback after authorizing, "
        "copy the <code>code=...</code> parameter from the URL and send it here with:</i>\n"
        "<code>/authcode YOUR_CODE</code>",
        disable_web_page_preview=True,
    )


async def cmd_authcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /authcode by exchanging a manually pasted OAuth authorization code for tokens."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    if not context.args:
        await update.message.reply_text("Usage: /authcode <oauth_code>")
        return

    code = " ".join(context.args).strip()
    db: Database = context.bot_data["db"]
    try:
        await exchange_code_for_tokens(code=code, settings=settings, db=db)
    except Exception:
        logger.exception("Failed to exchange OAuth code via /authcode")
        await update.message.reply_text("❌ Failed to exchange OAuth authorization code. Check /auth and try again.")
        return

    await update.message.reply_text("✅ Google Health connected successfully!")


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /today by returning a deterministic daily summary without AI calls."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    gh_client: GoogleHealthClient = context.bot_data["gh_client"]
    await update.message.chat.send_action(ChatAction.TYPING)
    try:
        today = datetime.now(settings.tz).date()
        summary = await get_daily_summary(gh_client, target_date=today, tz=settings.tz)
    except GoogleHealthAuthError as exc:
        await update.message.reply_text(f"🔐 {exc}")
        return
    except GoogleHealthAPIError:
        logger.exception("Error querying Google Health for /today")
        await update.message.reply_text("⚠️ Could not fetch today's Google Health data right now.")
        return

    await update.message.reply_html(format_daily_summary(summary))


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /summary by generating an on-demand weekly Coach summary."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    await update.message.chat.send_action(ChatAction.TYPING)
    deps = _get_deps(context, update.effective_user.id)
    try:
        text = await generate_weekly_summary_text(deps)
    except Exception:
        logger.exception("Error generating weekly summary")
        await update.message.reply_text("⚠️ Could not generate the weekly summary right now.")
        return

    await update.message.reply_text(text)


async def cmd_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /profile to display or clear the user's optional Coach profile."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    db: Database = context.bot_data["db"]
    user_id = update.effective_user.id
    active_lang = await resolve_user_language(settings, db, user_id)

    if context.args and context.args[0].lower() in ("clear", "reset"):
        await db.upsert_user_profile(
            user_id,
            goal="",
            dietary_preferences="",
            restrictions="",
            notes="",
        )
        cleared_msg = await localize_profile_message(settings, "🧹 Profile cleared.", active_lang)
        await update.message.reply_text(cleared_msg)
        return

    profile = await db.get_user_profile(user_id)
    base_html = format_profile(profile, active_language=active_lang)
    localized_html = await localize_profile_message(settings, base_html, active_lang)
    try:
        await update.message.reply_html(localized_html)
    except Exception:
        logger.warning("Falling back to base English profile HTML after Telegram reply failure")
        await update.message.reply_html(base_html)


async def _translate_stored_profile_if_present(
    settings: Settings,
    db: Database,
    user_id: int,
    *,
    target_language: str,
    preferred_language_value: str,
) -> None:
    """Translate non-empty stored profile fields when the user switches AI language."""
    existing = await db.get_user_profile(user_id)
    if existing and any(
        field.strip()
        for field in (
            existing.goal,
            existing.dietary_preferences,
            existing.restrictions,
            existing.notes,
        )
    ):
        try:
            translated = await translate_profile_fields(
                settings,
                goal=existing.goal,
                dietary_preferences=existing.dietary_preferences,
                restrictions=existing.restrictions,
                notes=existing.notes,
                target_language=target_language,
            )
            await db.upsert_user_profile(
                user_id,
                goal=translated.goal,
                dietary_preferences=translated.dietary_preferences,
                restrictions=translated.restrictions,
                notes=translated.notes,
                preferred_language=preferred_language_value,
            )
            return
        except Exception as exc:
            logger.warning("Failed to translate stored profile to %s: %s", target_language, exc)

    await db.upsert_user_profile(user_id, preferred_language=preferred_language_value)


async def cmd_language(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /language to view, set, or reset the preferred AI response language."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    db: Database = context.bot_data["db"]
    user_id = update.effective_user.id

    if not context.args:
        active_lang = await resolve_user_language(settings, db, user_id)
        await update.message.reply_html(
            f"🌐 <b>Active AI language:</b> <code>{html.escape(active_lang)}</code>\n\n"
            "Usage:\n"
            "• <code>/language &lt;language&gt;</code> (e.g., <code>/language en-US</code> or <code>/language Portuguese (Brazil)</code>)\n"
            "• <code>/language reset</code> — revert to default (<code>BOT_LANGUAGE</code>)"
        )
        return

    raw_arg = " ".join(context.args).strip()
    if raw_arg.lower() in ("reset", "default"):
        await _translate_stored_profile_if_present(
            settings,
            db,
            user_id,
            target_language=settings.bot_language,
            preferred_language_value="",
        )
        await update.message.reply_html(
            f"🌐 AI language reset to default: <code>{html.escape(settings.bot_language)}</code>."
        )
        return

    if not (1 <= len(raw_arg) <= 64):
        await update.message.reply_text("⚠️ Please provide a language name or tag between 1 and 64 characters.")
        return

    await _translate_stored_profile_if_present(
        settings,
        db,
        user_id,
        target_language=raw_arg,
        preferred_language_value=raw_arg,
    )
    await update.message.reply_html(
        f"✅ AI language updated to <code>{html.escape(raw_arg)}</code>."
    )


async def _send_new_draft_preview(
    *,
    update: Update,
    settings: Settings,
    db: Database,
    analysis: MealAnalysisResult,
    history_json: str,
    media_paths: list[str],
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
    )
    preview_text = format_meal_preview(analysis, granularity_mode=granularity, tz=settings.tz)
    keyboard = build_draft_keyboard(draft.id, granularity, len(analysis.items) > 1)
    sent = await update.message.reply_html(preview_text, reply_markup=keyboard)
    await db.update_meal_draft(draft.id, preview_message_id=sent.message_id)


async def _refine_existing_draft(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    draft_id: int,
    refinement_text: str | None = None,
    audio_bytes: bytes | None = None,
) -> None:
    assert update.message and update.effective_chat and update.effective_user
    draft = await db.get_meal_draft(draft_id)
    if not draft:
        return

    current = MealAnalysisResult.model_validate_json(draft.draft_json)
    now_local = datetime.now(settings.tz)
    language = await resolve_user_language(settings, db, update.effective_user.id)
    updated, updated_history_json = await refine_meal(
        settings,
        now_local=now_local,
        previous_history_json=draft.message_history_json,
        current_draft=current,
        refinement_text=refinement_text,
        audio_bytes=audio_bytes,
        language=language,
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
        tz=settings.tz,
    )
    keyboard = build_draft_keyboard(draft.id, draft.granularity_mode, len(updated.items) > 1)

    if draft.preview_message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=draft.chat_id,
                message_id=draft.preview_message_id,
                text=preview_text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            await update.message.reply_text("✏️ Preview updated above.")
            return
        except Exception:
            pass

    sent = await update.message.reply_html(preview_text, reply_markup=keyboard)
    await db.update_meal_draft(draft.id, preview_message_id=sent.message_id)


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle meal photos by optimizing the image, caching it securely, and creating a draft."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.message.photo or not update.effective_user:
        return

    db: Database = context.bot_data["db"]
    await update.message.chat.send_action(ChatAction.TYPING)

    photo = update.message.photo[-1]
    tg_file = await photo.get_file()
    raw_bytes = bytes(await tg_file.download_as_bytearray())
    optimized = optimize_image_bytes(raw_bytes)

    settings.media_cache_dir.mkdir(parents=True, exist_ok=True)
    _restrict_path_permissions(settings.media_cache_dir, 0o700)
    temp_path = settings.media_cache_dir / f"{uuid.uuid4().hex}.jpg"
    temp_path.write_bytes(optimized)
    _restrict_path_permissions(temp_path, 0o600)

    try:
        language = await resolve_user_language(settings, db, update.effective_user.id)
        analysis, history_json = await analyze_new_meal(
            settings,
            now_local=datetime.now(settings.tz),
            caption_or_text=update.message.caption,
            image_bytes=optimized,
            language=language,
        )
    except Exception:
        temp_path.unlink(missing_ok=True)
        logger.exception("Error analyzing meal photo")
        await update.message.reply_text("⚠️ Could not analyze the meal photo right now. Please try again.")
        return

    await _send_new_draft_preview(
        update=update,
        settings=settings,
        db=db,
        analysis=analysis,
        history_json=history_json,
        media_paths=[str(temp_path)],
    )


async def handle_voice_or_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle voice/audio messages by refining an active draft, logging a meal, or chatting with the Coach."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    voice = update.message.voice or update.message.audio
    if not voice:
        return

    db: Database = context.bot_data["db"]
    await update.message.chat.send_action(ChatAction.TYPING)

    tg_file = await voice.get_file()
    audio_bytes = bytes(await tg_file.download_as_bytearray())
    media_type = voice.mime_type or "audio/ogg"

    active_draft = await db.get_active_meal_draft(update.effective_user.id)
    if active_draft:
        try:
            await _refine_existing_draft(
                update=update,
                context=context,
                settings=settings,
                db=db,
                draft_id=active_draft.id,
                audio_bytes=audio_bytes,
            )
        except Exception:
            logger.exception("Error refining draft via audio")
            await update.message.reply_text("⚠️ Could not update the meal draft right now.")
        return

    try:
        route = await classify_intent(settings, audio_bytes=audio_bytes, audio_media_type=media_type)
        if route.intent == IntentKind.LOG_ENTRY:
            language = await resolve_user_language(settings, db, update.effective_user.id)
            analysis, history_json = await analyze_new_meal(
                settings,
                now_local=datetime.now(settings.tz),
                audio_bytes=audio_bytes,
                audio_media_type=media_type,
                language=language,
            )
            await _send_new_draft_preview(
                update=update,
                settings=settings,
                db=db,
                analysis=analysis,
                history_json=history_json,
                media_paths=[],
            )
            return

        deps = _get_deps(context, update.effective_user.id)
        reply = await run_coach_chat(deps, audio_bytes=audio_bytes, audio_media_type=media_type)
        await update.message.reply_text(reply)
    except Exception:
        logger.exception("Error processing voice/audio message")
        await update.message.reply_text("⚠️ Could not process the audio message right now.")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle free-form text messages by refining an active draft, logging a meal, or chatting with the Coach."""
    settings: Settings = context.bot_data["settings"]
    if (
        not _is_authorized(update, settings)
        or not update.message
        or not update.message.text
        or not update.effective_user
    ):
        return

    text = update.message.text.strip()
    if not text:
        return

    db: Database = context.bot_data["db"]
    await update.message.chat.send_action(ChatAction.TYPING)

    active_draft = await db.get_active_meal_draft(update.effective_user.id)
    if active_draft:
        try:
            await _refine_existing_draft(
                update=update,
                context=context,
                settings=settings,
                db=db,
                draft_id=active_draft.id,
                refinement_text=text,
            )
        except Exception:
            logger.exception("Error refining draft via text")
            await update.message.reply_text("⚠️ Could not update the meal draft right now.")
        return

    try:
        route = await classify_intent(settings, text=text)
        if route.intent == IntentKind.LOG_ENTRY:
            language = await resolve_user_language(settings, db, update.effective_user.id)
            analysis, history_json = await analyze_new_meal(
                settings,
                now_local=datetime.now(settings.tz),
                caption_or_text=text,
                language=language,
            )
            await _send_new_draft_preview(
                update=update,
                settings=settings,
                db=db,
                analysis=analysis,
                history_json=history_json,
                media_paths=[],
            )
            return

        deps = _get_deps(context, update.effective_user.id)
        reply = await run_coach_chat(deps, text=text)
        await update.message.reply_text(reply)
    except Exception:
        logger.exception("Error processing text message")
        await update.message.reply_text("⚠️ An error occurred while generating a response. Please try again.")
