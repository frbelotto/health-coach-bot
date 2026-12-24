"""Thin message router for /cancel and free-form text messages across domain features."""

from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from app.config import Settings
from app.db import Database
from app.telegram.concurrency import get_user_locks
from app.telegram.deps import get_authorized_and_i18n, refresh_user_and_i18n
from app.telegram.features.account import build_start_welcome_html
from app.telegram.features.admin import handle_announce_text_capture
from app.telegram.features.llm_setup import handle_llm_text_input
from app.telegram.features.meals import handle_meal_or_coach_input
from app.telegram.features.profile import handle_profile_text_capture
from app.telegram.messaging import reply_html_safe
from app.telegram.state import cancel_active_user_state


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cancel any active ephemeral text-input setup flow for the authenticated user."""
    auth = await get_authorized_and_i18n(update, context)
    if auth is None or not update.message:
        return
    user, _i18n = auth
    uid = user.telegram_user_id

    async with get_user_locks(context.bot_data).acquire(uid):
        refreshed = await refresh_user_and_i18n(context, uid)
        if refreshed is None:
            return
        user, i18n = refreshed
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
            elif flow == "weekly_time":
                await update.message.reply_text(i18n.msg("profile.weekly_time_cancelled"))
            elif flow == "barcode":
                await update.message.reply_text("❌ Barcode scan cancelled.")
            elif flow == "llm_setup":
                await update.message.reply_text("❌ AI provider setup cancelled. Run /llm anytime.")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Route free-form text messages to active capture flows, draft refinement, or Coach chat."""
    settings: Settings = context.bot_data["settings"]
    auth = await get_authorized_and_i18n(update, context)
    if auth is None or not update.message or not update.message.text or not update.effective_user:
        return

    text = update.message.text.strip()
    if not text:
        return

    if await handle_llm_text_input(update, context):
        return

    user_id = update.effective_user.id
    async with get_user_locks(context.bot_data).acquire(user_id):
        refreshed = await refresh_user_and_i18n(context, user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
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
