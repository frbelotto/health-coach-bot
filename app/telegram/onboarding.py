from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ApplicationHandlerStop, ContextTypes

from app.config import Settings
from app.db import Database
from app.i18n.service import CatalogTranslatorFn, I18nService
from app.i18n.translator import parse_onboarding_input
from app.telegram.admin import (
    extract_invite_token,
    get_authorized_user,
    handle_invite_redemption,
    sync_user_commands,
)
from app.telegram.callbacks import answer_callback_safe
from app.telegram.handlers import build_start_welcome_html, send_typing_safe
from app.telegram.jobs import schedule_weekly_summary_job
from app.telegram.llm_setup import (
    handle_llm_callback,
    handle_llm_text_input,
    has_active_llm_setup_state,
)

logger = logging.getLogger(__name__)


def build_onboarding_confirm_keyboard(i18n: I18nService) -> InlineKeyboardMarkup:
    """Build the 2-button English confirmation keyboard for onboarding."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(i18n.onboarding("btn_confirm"), callback_data="onb:confirm"),
                InlineKeyboardButton(i18n.onboarding("btn_retry"), callback_data="onb:retry"),
            ]
        ]
    )


def build_regen_retry_keyboard(i18n: I18nService) -> InlineKeyboardMarkup:
    """Build the manual retry button shown when startup locale regeneration fails."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(i18n.onboarding("btn_regen_retry"), callback_data="regen:retry")]]
    )


def _format_delay_label(seconds: float) -> str:
    """Format retry delay in a human-readable English label."""
    total_seconds = max(int(round(seconds)), 1)
    if total_seconds % 3600 == 0:
        hours = total_seconds // 3600
        return f"{hours} hour" if hours == 1 else f"{hours} hours"
    if total_seconds % 60 == 0:
        minutes = total_seconds // 60
        return f"{minutes} min"
    return f"{total_seconds}s"


async def _sync_bot_commands(bot, i18n: I18nService, *, settings: Settings | None = None) -> None:
    """Register localized Telegram slash command descriptions without failing the flow."""
    if settings is not None and settings.admin_telegram_user_id > 0:
        await sync_user_commands(
            bot,
            settings.admin_telegram_user_id,
            is_admin_user=True,
            i18n=i18n,
        )
        return
    try:
        await bot.set_my_commands(i18n.bot_commands())
    except Exception as exc:
        logger.warning("Could not register Telegram bot commands: %s", exc)


async def handle_onboarding_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group -1 gate blocking normal handlers until onboarding and locale catalogs are ready."""
    i18n: I18nService = context.bot_data["i18n"]
    if i18n.is_ready:
        return

    db: Database = context.bot_data["db"]
    raw_token = extract_invite_token(update.message.text if update.message else None)
    if raw_token is not None and await handle_invite_redemption(update, context, raw_token):
        raise ApplicationHandlerStop

    if await get_authorized_user(update, db) is None:
        raise ApplicationHandlerStop

    if not update.message:
        raise ApplicationHandlerStop

    if update.effective_user:
        uid = update.effective_user.id
        msg_text = (update.message.text or "").strip()
        if msg_text.startswith("/llm"):
            return
        if has_active_llm_setup_state(context, uid) and await handle_llm_text_input(
            update, context
        ):
            raise ApplicationHandlerStop

    settings: Settings = context.bot_data["settings"]

    # Configured instance waiting for background locale regeneration
    if i18n.is_configured:
        regen = i18n.regen_state
        if regen.status == "failed":
            await update.message.reply_text(
                i18n.onboarding(
                    "regen_failed_paused",
                    language_code=i18n.language_code,
                    max_attempts=regen.max_attempts,
                ),
                reply_markup=build_regen_retry_keyboard(i18n),
            )
        else:
            await update.message.reply_text(i18n.onboarding("regen_in_progress"))
        raise ApplicationHandlerStop

    state = i18n.onboarding_state
    async with state.lock:
        if i18n.is_ready:
            return

        # First interaction on an unconfigured instance: show English instructions with 0 LLM calls
        if state.stage == "idle":
            state.stage = "awaiting_input"
            await update.message.reply_html(i18n.onboarding("welcome"))
            raise ApplicationHandlerStop

        text = (update.message.text or "").strip() if update.message.text else ""
        is_command = text.startswith("/")
        if not text or is_command:
            await update.message.reply_html(i18n.onboarding("non_text_reminder"))
            raise ApplicationHandlerStop

        await send_typing_safe(update.message.chat)
        user_id = (
            update.effective_user.id if update.effective_user else settings.admin_telegram_user_id
        )
        llm_config = await db.get_user_llm_config(user_id)
        if llm_config is None:
            await update.message.reply_text(
                "🤖 Please configure your AI provider first with /llm before setting up language and timezone."
            )
            raise ApplicationHandlerStop
        try:
            parsed = await parse_onboarding_input(
                llm_config,
                text,
                existing_language_code=state.language_code,
                existing_language_name=state.language_name,
                existing_timezone=state.iana_timezone,
            )
        except Exception:
            logger.exception("Error parsing onboarding input")
            await update.message.reply_text(i18n.onboarding("parse_error"))
            raise ApplicationHandlerStop from None

        if not parsed.missing_language and parsed.language_code and parsed.language_name:
            state.language_code = parsed.language_code.strip()
            state.language_name = parsed.language_name.strip()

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
                reply_markup=build_onboarding_confirm_keyboard(i18n),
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
    """Group -1 callback gate handling onboarding confirmation/retry and locale regeneration retry."""
    i18n: I18nService = context.bot_data["i18n"]
    if i18n.is_ready:
        return

    db: Database = context.bot_data["db"]
    if await get_authorized_user(update, db) is None:
        raise ApplicationHandlerStop

    settings: Settings = context.bot_data["settings"]

    query = update.callback_query
    if not query:
        raise ApplicationHandlerStop

    if query.data and query.data.startswith("llm:"):
        await handle_llm_callback(update, context)
        raise ApplicationHandlerStop

    await answer_callback_safe(query)

    # Configured instance waiting for background locale regeneration
    if i18n.is_configured:
        if query.data == "regen:retry":
            regen = i18n.regen_state
            async with regen.lock:
                if i18n.is_ready:
                    return
                regen.status = "regenerating"
                try:
                    uid = (
                        update.effective_user.id
                        if update.effective_user
                        else settings.admin_telegram_user_id
                    )
                    llm_config = await db.get_user_llm_config(uid)
                    await i18n.ensure_locales_generated(llm_config)
                except Exception:
                    logger.exception("Manual locale regeneration retry failed")
                    regen.status = "failed"
                    await query.edit_message_text(
                        i18n.onboarding(
                            "regen_failed_paused",
                            language_code=i18n.language_code,
                            max_attempts=regen.max_attempts,
                        ),
                        reply_markup=build_regen_retry_keyboard(i18n),
                    )
                    raise ApplicationHandlerStop from None

                await _sync_bot_commands(context.bot, i18n, settings=settings)
                await query.edit_message_text(i18n.msg("jobs.locales_restored"))
                raise ApplicationHandlerStop

        await query.edit_message_text(i18n.onboarding("regen_in_progress"))
        raise ApplicationHandlerStop

    state = i18n.onboarding_state
    async with state.lock:
        if i18n.is_ready:
            return

        if state.stage == "idle":
            state.stage = "awaiting_input"
            if query.message:
                await query.message.reply_html(i18n.onboarding("welcome"))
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

            await query.edit_message_text(
                i18n.onboarding(
                    "translating",
                    language_name=html.escape(lang_name),
                    iana_timezone=html.escape(iana_tz),
                ),
                parse_mode="HTML",
                reply_markup=None,
            )

            try:
                uid = (
                    update.effective_user.id
                    if update.effective_user
                    else settings.admin_telegram_user_id
                )
                llm_config = await db.get_user_llm_config(uid)
                await i18n.complete_onboarding(
                    llm_config,
                    language_code=lang_code,
                    language_name=lang_name,
                    iana_timezone=iana_tz,
                )
            except Exception:
                logger.exception("Onboarding catalog translation failed")
                await query.edit_message_text(
                    i18n.onboarding(
                        "translation_error",
                        language_name=html.escape(lang_name),
                        iana_timezone=html.escape(iana_tz),
                    ),
                    parse_mode="HTML",
                    reply_markup=build_onboarding_confirm_keyboard(i18n),
                )
                raise ApplicationHandlerStop from None

            state.reset()
            await _sync_bot_commands(context.bot, i18n, settings=settings)
            schedule_weekly_summary_job(context.application, settings, i18n)

            welcome_html = await build_start_welcome_html(db, i18n)
            if query.message:
                await query.message.reply_html(welcome_html)
            raise ApplicationHandlerStop

        if query.message:
            await query.message.reply_html(i18n.onboarding("welcome"))
        raise ApplicationHandlerStop


async def run_startup_locale_regeneration(
    application,
    settings: Settings,
    i18n: I18nService,
    *,
    retry_delays: tuple[float, ...] = (300.0, 900.0, 3600.0),
    translator: CatalogTranslatorFn | None = None,
) -> None:
    """Regenerate missing/outdated locale catalogs in background without blocking /healthz."""
    if not i18n.is_configured:
        return

    if i18n.is_ready:
        await _sync_bot_commands(application.bot, i18n, settings=settings)
        return

    bot_data = getattr(application, "bot_data", {}) or {}
    db: Database | None = bot_data.get("db")
    admin_llm = (
        await db.get_user_llm_config(settings.admin_telegram_user_id)
        if db is not None and settings.admin_telegram_user_id > 0
        else None
    )
    if admin_llm is None and translator is None:
        logger.info("Skipping startup locale regeneration: no admin BYOK LLM configured yet.")
        return

    regen = i18n.regen_state
    max_attempts = 1 + len(retry_delays)
    regen.max_attempts = max_attempts

    for attempt_idx in range(1, max_attempts + 1):
        if i18n.is_ready:
            return

        succeeded = False
        async with regen.lock:
            if i18n.is_ready:
                return
            regen.attempt = attempt_idx
            regen.status = "regenerating"
            try:
                await i18n.ensure_locales_generated(admin_llm, translator=translator)
                succeeded = True
            except Exception as exc:
                logger.warning(
                    "Startup locale regeneration failed (%s/%s): %s",
                    attempt_idx,
                    max_attempts,
                    exc,
                )
                regen.notified_failure = True

        if succeeded:
            await _sync_bot_commands(application.bot, i18n, settings=settings)
            if regen.notified_failure and settings.admin_telegram_user_id > 0:
                try:
                    await application.bot.send_message(
                        chat_id=settings.admin_telegram_user_id,
                        text=i18n.msg("jobs.locales_restored"),
                    )
                except Exception as exc:
                    logger.warning("Failed to send locales_restored notice: %s", exc)
            return

        if attempt_idx <= len(retry_delays):
            delay = retry_delays[attempt_idx - 1]
            if settings.admin_telegram_user_id > 0:
                try:
                    await application.bot.send_message(
                        chat_id=settings.admin_telegram_user_id,
                        text=i18n.onboarding(
                            "regen_retry_scheduled",
                            language_code=i18n.language_code,
                            attempt=attempt_idx,
                            max_attempts=max_attempts,
                            delay_label=_format_delay_label(delay),
                        ),
                        reply_markup=build_regen_retry_keyboard(i18n),
                    )
                except Exception as exc:
                    logger.warning("Failed to notify user of regeneration retry: %s", exc)
            await asyncio.sleep(delay)
        else:
            regen.status = "failed"
            if settings.admin_telegram_user_id > 0:
                try:
                    await application.bot.send_message(
                        chat_id=settings.admin_telegram_user_id,
                        text=i18n.onboarding(
                            "regen_failed_paused",
                            language_code=i18n.language_code,
                            max_attempts=max_attempts,
                        ),
                        reply_markup=build_regen_retry_keyboard(i18n),
                    )
                except Exception as exc:
                    logger.warning("Failed to notify user of paused regeneration: %s", exc)
