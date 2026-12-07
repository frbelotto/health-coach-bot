from __future__ import annotations

import html
import logging
import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from app.ai.analyzer import analyze_new_meal, optimize_image_bytes, refine_meal
from app.ai.coach import (
    CoachDeps,
    format_daily_summary_with_ai,
    generate_weekly_summary_text,
    run_coach_chat,
)
from app.ai.models import IntentKind, MealAnalysisResult
from app.ai.router import classify_intent
from app.barcode import (
    BarcodeLookupStatus,
    build_meal_analysis_from_product,
    decode_barcode_async,
    fetch_openfoodfacts_product,
    format_product_context_for_llm,
)
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAPIError, GoogleHealthAuthError, GoogleHealthClient
from app.google_health.queries import get_daily_summary
from app.i18n.service import I18nService
from app.oauth_server import build_authorization_url, exchange_code_for_tokens
from app.telegram.callbacks import build_draft_keyboard
from app.telegram.formatters import format_meal_preview, format_profile

logger = logging.getLogger(__name__)


def _is_authorized(update: Update, settings: Settings) -> bool:
    user = update.effective_user
    if not user:
        return False
    if settings.allowed_telegram_user_id <= 0:
        return False
    return user.id == settings.allowed_telegram_user_id


def _get_deps(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> CoachDeps:
    i18n: I18nService = context.bot_data["i18n"]
    return CoachDeps(
        settings=context.bot_data["settings"],
        db=context.bot_data["db"],
        gh_client=context.bot_data["gh_client"],
        telegram_user_id=user_id,
        language=i18n.language_code,
        tz=i18n.tz,
    )


def _restrict_path_permissions(path: Path, mode: int) -> None:
    """Restrict filesystem permissions on POSIX hosts; ignore errors on unsupported filesystems."""
    if os.name != "posix":
        return
    try:
        os.chmod(path, mode)
    except OSError as exc:
        logger.warning("Could not apply permissions %o to %s: %s", mode, path, exc)


async def build_start_welcome_html(db: Database, i18n: I18nService) -> str:
    """Build the localized /start welcome HTML message with Google Health connection status."""
    tokens = await db.get_oauth_tokens()
    status = i18n.msg("start.status_connected") if tokens else i18n.msg("start.status_disconnected")
    return i18n.msg(
        "start.welcome",
        status=status,
        cmd_barcode=html.escape(i18n.command("barcode")),
        cmd_today=html.escape(i18n.command("today")),
        cmd_summary=html.escape(i18n.command("summary")),
        cmd_profile=html.escape(i18n.command("profile")),
        cmd_auth=html.escape(i18n.command("auth")),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start by showing connection status, usage tips, and available commands."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]
    await update.message.reply_html(await build_start_welcome_html(db, i18n))


async def cmd_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /auth by sending Tailscale and direct Google OAuth links."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]
    base = settings.public_base_url.rstrip("/")
    local_start = f"{base}/oauth/start"
    google_url = await build_authorization_url(settings, db)

    await update.message.reply_html(
        i18n.msg(
            "auth.instructions",
            tailscale_url=html.escape(local_start),
            google_url=html.escape(google_url),
        ),
        disable_web_page_preview=True,
    )


async def cmd_authcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /authcode by exchanging a manually pasted OAuth authorization code for tokens."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    i18n: I18nService = context.bot_data["i18n"]
    if not context.args:
        await update.message.reply_text(i18n.msg("auth.code_usage"))
        return

    code = " ".join(context.args).strip()
    db: Database = context.bot_data["db"]
    try:
        await exchange_code_for_tokens(code=code, settings=settings, db=db)
    except Exception:
        logger.exception("Failed to exchange OAuth code via /authcode")
        await update.message.reply_text(i18n.msg("auth.code_failed"))
        return

    await update.message.reply_text(i18n.msg("auth.code_success"))


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /today by fetching today's Google Health summary and formatting it via AI."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message:
        return

    gh_client: GoogleHealthClient = context.bot_data["gh_client"]
    i18n: I18nService = context.bot_data["i18n"]
    await update.message.chat.send_action(ChatAction.TYPING)
    try:
        today = datetime.now(i18n.tz).date()
        summary = await get_daily_summary(gh_client, target_date=today, tz=i18n.tz)
        formatted = await format_daily_summary_with_ai(
            settings,
            summary,
            language=i18n.language_code,
        )
    except GoogleHealthAuthError as exc:
        await update.message.reply_text(f"🔐 {i18n.msg(f'auth_errors.{exc.error_key}')}")
        return
    except (GoogleHealthAPIError, Exception):
        logger.exception("Error generating /today summary")
        await update.message.reply_text(i18n.msg("today.error"))
        return

    await update.message.reply_text(formatted)


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /summary by generating an on-demand weekly Coach summary."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    i18n: I18nService = context.bot_data["i18n"]
    await update.message.chat.send_action(ChatAction.TYPING)
    deps = _get_deps(context, update.effective_user.id)
    try:
        text = await generate_weekly_summary_text(deps)
    except Exception:
        logger.exception("Error generating weekly summary")
        await update.message.reply_text(i18n.msg("summary.error"))
        return

    await update.message.reply_text(text)


async def cmd_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /profile deterministically to display or clear the user's optional Coach profile."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]
    user_id = update.effective_user.id

    if context.args and context.args[0].lower() in ("clear", "reset"):
        await db.upsert_user_profile(
            user_id,
            goal="",
            dietary_preferences="",
            restrictions="",
            notes="",
        )
        await update.message.reply_text(i18n.msg("profile.cleared"))
        return

    profile = await db.get_user_profile(user_id)
    await update.message.reply_html(format_profile(profile, i18n=i18n))


_BARCODE_CAPTION_RE = re.compile(r"^/barcode(?:@\w+)?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_BARCODE_PENDING_TTL = timedelta(minutes=5)


def _extract_barcode_caption(caption: str | None) -> tuple[bool, str]:
    """Return (is_barcode_command, trailing_consumption_text) for photo/document captions."""
    if not caption:
        return False, ""
    match = _BARCODE_CAPTION_RE.match(caption.strip())
    if not match:
        return False, caption.strip()
    return True, (match.group(1) or "").strip()


def _pop_active_barcode_pending(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> str | None:
    """Pop and return pending /barcode consumption text if it has not expired."""
    pending: dict[int, tuple[datetime, str]] = context.bot_data.setdefault("barcode_pending", {})
    entry = pending.pop(user_id, None)
    if not entry:
        return None
    expires_at, consumption_text = entry
    if datetime.now(UTC) > expires_at:
        return None
    return consumption_text


async def cmd_barcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /barcode by placing the user in a short-lived awaiting-photo state."""
    settings: Settings = context.bot_data["settings"]
    if not _is_authorized(update, settings) or not update.message or not update.effective_user:
        return

    i18n: I18nService = context.bot_data["i18n"]
    consumption_text = " ".join(context.args).strip() if context.args else ""
    pending: dict[int, tuple[datetime, str]] = context.bot_data.setdefault("barcode_pending", {})
    pending[update.effective_user.id] = (datetime.now(UTC) + _BARCODE_PENDING_TTL, consumption_text)
    await update.message.reply_text(i18n.msg("barcode.awaiting_photo"))


_A_TAG_RE = re.compile(r'<a\s+href="([^"]+)"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_ANY_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_plain_text(html_text: str) -> str:
    """Convert Telegram HTML into readable plain text while preserving link URLs."""
    with_links = _A_TAG_RE.sub(r"\2 (\1)", html_text)
    stripped = _ANY_TAG_RE.sub("", with_links)
    return html.unescape(stripped)


async def _reply_html_safe(message: Any, html_text: str, **kwargs: Any) -> Any:
    """Send an HTML reply, falling back to plain text if Telegram rejects malformed HTML entities."""
    try:
        return await message.reply_html(html_text, **kwargs)
    except BadRequest as exc:
        logger.warning("Telegram rejected HTML reply (%s); falling back to plain text.", exc)
        return await message.reply_text(_html_to_plain_text(html_text), **kwargs)


async def _process_barcode_photo(
    *,
    update: Update,
    settings: Settings,
    db: Database,
    i18n: I18nService,
    raw_bytes: bytes,
    consumption_text: str,
) -> None:
    """Decode barcode locally, query Open Food Facts, and open a meal draft or contribution hint."""
    assert update.message
    barcode = await decode_barcode_async(raw_bytes)
    if not barcode:
        await update.message.reply_text(i18n.msg("barcode.decode_failed"))
        return

    lookup = await fetch_openfoodfacts_product(
        barcode,
        user_agent=settings.openfoodfacts_user_agent,
        language=i18n.language_code,
    )
    if lookup.status == BarcodeLookupStatus.NOT_FOUND:
        await _reply_html_safe(
            update.message,
            i18n.msg(
                "barcode.not_found",
                barcode=html.escape(barcode),
                product_url=html.escape(lookup.product_url),
                contribute_url=html.escape(lookup.contribute_url),
            ),
            disable_web_page_preview=True,
        )
        return

    if lookup.status == BarcodeLookupStatus.INCOMPLETE_NUTRITION:
        await _reply_html_safe(
            update.message,
            i18n.msg(
                "barcode.incomplete_nutrition",
                barcode=html.escape(barcode),
                product_name=html.escape(lookup.product_name or barcode),
                product_url=html.escape(lookup.product_url),
                contribute_url=html.escape(lookup.contribute_url),
            ),
            disable_web_page_preview=True,
        )
        return

    if lookup.status != BarcodeLookupStatus.FOUND or not lookup.product:
        await update.message.reply_text(i18n.msg("barcode.api_error"))
        return

    now_local = datetime.now(i18n.tz)
    if consumption_text.strip():
        try:
            analysis, history_json = await analyze_new_meal(
                settings,
                now_local=now_local,
                caption_or_text=format_product_context_for_llm(lookup.product, consumption_text),
                image_bytes=None,
                language=i18n.language_code,
                iana_timezone=i18n.iana_timezone,
            )
        except Exception:
            logger.exception("Error scaling barcode product %s with consumption note", barcode)
            await update.message.reply_text(i18n.msg("errors.process_text"))
            return
    else:
        analysis = build_meal_analysis_from_product(lookup.product, now_local=now_local)
        history_json = ""

    await _send_new_draft_preview(
        update=update,
        settings=settings,
        db=db,
        i18n=i18n,
        analysis=analysis,
        history_json=history_json,
        media_paths=[],
    )


async def _send_new_draft_preview(
    *,
    update: Update,
    settings: Settings,
    db: Database,
    i18n: I18nService,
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
    preview_text = format_meal_preview(analysis, granularity_mode=granularity, tz=i18n.tz, i18n=i18n)
    keyboard = build_draft_keyboard(draft.id, granularity, len(analysis.items) > 1, i18n)
    sent = await update.message.reply_html(preview_text, reply_markup=keyboard)
    await db.update_meal_draft(draft.id, preview_message_id=sent.message_id)


async def _refine_existing_draft(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    i18n: I18nService,
    draft_id: int,
    refinement_text: str | None = None,
    audio_bytes: bytes | None = None,
) -> None:
    assert update.message and update.effective_chat and update.effective_user
    draft = await db.get_meal_draft(draft_id)
    if not draft:
        return

    current = MealAnalysisResult.model_validate_json(draft.draft_json)
    now_local = datetime.now(i18n.tz)
    updated, updated_history_json = await refine_meal(
        settings,
        now_local=now_local,
        previous_history_json=draft.message_history_json,
        current_draft=current,
        refinement_text=refinement_text,
        audio_bytes=audio_bytes,
        language=i18n.language_code,
        iana_timezone=i18n.iana_timezone,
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
    )
    keyboard = build_draft_keyboard(draft.id, draft.granularity_mode, len(updated.items) > 1, i18n)

    if draft.preview_message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=draft.chat_id,
                message_id=draft.preview_message_id,
                text=preview_text,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            await update.message.reply_text(i18n.msg("meal.preview_updated"))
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
    i18n: I18nService = context.bot_data["i18n"]
    await update.message.chat.send_action(ChatAction.TYPING)

    photo = update.message.photo[-1]
    tg_file = await photo.get_file()
    raw_bytes = bytes(await tg_file.download_as_bytearray())

    is_barcode_cmd, caption_text = _extract_barcode_caption(update.message.caption)
    pending_text = _pop_active_barcode_pending(context, update.effective_user.id)
    if is_barcode_cmd or pending_text is not None:
        combined_consumption = " ".join(part for part in (pending_text, caption_text) if part).strip()
        await _process_barcode_photo(
            update=update,
            settings=settings,
            db=db,
            i18n=i18n,
            raw_bytes=raw_bytes,
            consumption_text=combined_consumption,
        )
        return

    optimized = optimize_image_bytes(raw_bytes)

    settings.media_cache_dir.mkdir(parents=True, exist_ok=True)
    _restrict_path_permissions(settings.media_cache_dir, 0o700)
    temp_path = settings.media_cache_dir / f"{uuid.uuid4().hex}.jpg"
    temp_path.write_bytes(optimized)
    _restrict_path_permissions(temp_path, 0o600)

    try:
        analysis, history_json = await analyze_new_meal(
            settings,
            now_local=datetime.now(i18n.tz),
            caption_or_text=update.message.caption,
            image_bytes=optimized,
            language=i18n.language_code,
            iana_timezone=i18n.iana_timezone,
        )
    except Exception:
        temp_path.unlink(missing_ok=True)
        logger.exception("Error analyzing meal photo")
        await update.message.reply_text(i18n.msg("errors.analyze_photo"))
        return

    await _send_new_draft_preview(
        update=update,
        settings=settings,
        db=db,
        i18n=i18n,
        analysis=analysis,
        history_json=history_json,
        media_paths=[str(temp_path)],
    )


async def handle_image_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle uncompressed image documents when sent for /barcode scanning."""
    settings: Settings = context.bot_data["settings"]
    if (
        not _is_authorized(update, settings)
        or not update.message
        or not update.message.document
        or not update.effective_user
    ):
        return

    is_barcode_cmd, caption_text = _extract_barcode_caption(update.message.caption)
    pending_text = _pop_active_barcode_pending(context, update.effective_user.id)
    if not is_barcode_cmd and pending_text is None:
        return

    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]
    await update.message.chat.send_action(ChatAction.TYPING)

    tg_file = await update.message.document.get_file()
    raw_bytes = bytes(await tg_file.download_as_bytearray())
    combined_consumption = " ".join(part for part in (pending_text, caption_text) if part).strip()
    await _process_barcode_photo(
        update=update,
        settings=settings,
        db=db,
        i18n=i18n,
        raw_bytes=raw_bytes,
        consumption_text=combined_consumption,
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
    i18n: I18nService = context.bot_data["i18n"]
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
                i18n=i18n,
                draft_id=active_draft.id,
                audio_bytes=audio_bytes,
            )
        except Exception:
            logger.exception("Error refining draft via audio")
            await update.message.reply_text(i18n.msg("errors.refine_draft"))
        return

    try:
        route = await classify_intent(settings, audio_bytes=audio_bytes, audio_media_type=media_type)
        if route.intent == IntentKind.LOG_ENTRY:
            analysis, history_json = await analyze_new_meal(
                settings,
                now_local=datetime.now(i18n.tz),
                audio_bytes=audio_bytes,
                audio_media_type=media_type,
                language=i18n.language_code,
                iana_timezone=i18n.iana_timezone,
            )
            await _send_new_draft_preview(
                update=update,
                settings=settings,
                db=db,
                i18n=i18n,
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
        await update.message.reply_text(i18n.msg("errors.process_audio"))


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
    i18n: I18nService = context.bot_data["i18n"]
    await update.message.chat.send_action(ChatAction.TYPING)

    active_draft = await db.get_active_meal_draft(update.effective_user.id)
    if active_draft:
        try:
            await _refine_existing_draft(
                update=update,
                context=context,
                settings=settings,
                db=db,
                i18n=i18n,
                draft_id=active_draft.id,
                refinement_text=text,
            )
        except Exception:
            logger.exception("Error refining draft via text")
            await update.message.reply_text(i18n.msg("errors.refine_draft"))
        return

    try:
        route = await classify_intent(settings, text=text)
        if route.intent == IntentKind.LOG_ENTRY:
            analysis, history_json = await analyze_new_meal(
                settings,
                now_local=datetime.now(i18n.tz),
                caption_or_text=text,
                language=i18n.language_code,
                iana_timezone=i18n.iana_timezone,
            )
            await _send_new_draft_preview(
                update=update,
                settings=settings,
                db=db,
                i18n=i18n,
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
        await update.message.reply_text(i18n.msg("errors.process_text"))
