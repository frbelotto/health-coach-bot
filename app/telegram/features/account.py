"""Account lifecycle handlers: /start, /auth, /disconnect, /delete_data, and offboarding."""

from __future__ import annotations

import html
import logging
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from app.config import Settings
from app.db import Database, UserRecord
from app.google_health.oauth import revoke_google_token
from app.oauth_server import build_authorization_url
from app.telegram.auth import extract_invite_token, handle_invite_redemption
from app.telegram.concurrency import get_user_locks
from app.telegram.deps import I18nLike, get_authorized_and_i18n, refresh_user_and_i18n
from app.telegram.messaging import edit_query_message_safe
from app.telegram.state import (
    cleanup_user_media_paths,
    purge_user_runtime_and_external_state,
)

logger = logging.getLogger(__name__)


async def build_start_welcome_html(
    db: Database,
    i18n: I18nLike,
    telegram_user_id: int,
) -> str:
    """Build the localized /start welcome HTML message with Google Health connection status."""
    tokens = await db.get_oauth_tokens(telegram_user_id)
    status = i18n.msg("start.status_connected") if tokens else i18n.msg("start.status_disconnected")
    return i18n.msg(
        "start.welcome",
        status=status,
        cmd_barcode=html.escape(i18n.command("barcode")),
        cmd_today=html.escape(i18n.command("today")),
        cmd_summary=html.escape(i18n.command("summary")),
        cmd_profile=html.escape(i18n.command("profile")),
        cmd_llm=html.escape(i18n.command("llm")),
        cmd_auth=html.escape(i18n.command("auth")),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /start (including invite deep-links) by showing connection status and commands."""
    if not update.message:
        return
    raw_token = extract_invite_token(context.args)
    if raw_token is not None:
        if await handle_invite_redemption(update, context, raw_token):
            return
    auth = await get_authorized_and_i18n(update, context)
    if auth is None:
        return
    user, i18n = auth
    db: Database = context.bot_data["db"]
    await update.message.reply_html(await build_start_welcome_html(db, i18n, user.telegram_user_id))


async def cmd_auth(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /auth by gating on privacy consent and sending a 1-tap Google OAuth link."""
    settings: Settings = context.bot_data["settings"]
    auth = await get_authorized_and_i18n(update, context)
    if auth is None or not update.message:
        return
    user, i18n = auth
    if user.privacy_accepted_at is None:
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton(i18n.button("privacy_accept"), callback_data="privacy:accept")]]
        )
        await update.message.reply_html(
            i18n.msg("auth.privacy_notice"),
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        return

    db: Database = context.bot_data["db"]
    google_url = await build_authorization_url(settings, db, user.telegram_user_id)
    await update.message.reply_html(
        i18n.msg("auth.instructions", google_url=html.escape(google_url)),
        disable_web_page_preview=True,
    )


async def cmd_disconnect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /disconnect by revoking and deleting the user's Google Health OAuth tokens."""
    auth = await get_authorized_and_i18n(update, context)
    if auth is None or not update.message:
        return
    user, _i18n = auth
    db: Database = context.bot_data["db"]
    async with get_user_locks(context.bot_data).acquire(user.telegram_user_id):
        refreshed = await refresh_user_and_i18n(context, user.telegram_user_id)
        if refreshed is None:
            return
        user, i18n = refreshed
        tokens = await db.get_oauth_tokens(user.telegram_user_id)
        if tokens is None:
            await update.message.reply_text(i18n.msg("disconnect.not_connected"))
            return

        await revoke_google_token(tokens.refresh_token or tokens.access_token)
        await db.delete_oauth_tokens(user.telegram_user_id)
        gh_client = context.bot_data.get("gh_client")
        discard_fn = getattr(gh_client, "discard_refresh_lock", None)
        if callable(discard_fn):
            discard_fn(user.telegram_user_id)
        await update.message.reply_html(i18n.msg("disconnect.success"))


async def cmd_delete_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /delete_data by prompting for explicit confirmation before purging user data."""
    auth = await get_authorized_and_i18n(update, context)
    if auth is None or not update.message:
        return
    user, i18n = auth
    prompt_key = (
        "delete_data.confirm_admin" if user.role == "admin" else "delete_data.confirm_member"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    i18n.button("delete_data_confirm"),
                    callback_data="deldata:confirm",
                ),
                InlineKeyboardButton(
                    i18n.button("delete_data_cancel"),
                    callback_data="deldata:cancel",
                ),
            ]
        ]
    )
    await update.message.reply_html(i18n.msg(prompt_key), reply_markup=keyboard)


async def offboard_user(
    *,
    user_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    settings: Settings,
    preserve_admin_role: bool = False,
    revoke_fn: Any = None,
) -> tuple[bool, int, list[str]]:
    """Revoke external access, purge runtime state, delete SQLite data, and clean legacy media.

    Intent:
        Single offboarding path shared by ``deldata:confirm`` and ``/revoke``
        so token revocation, retry cancellation, state clearing, command removal,
        and SQLite deletion never drift.

    Constraints:
        - Caller must already hold ``UserLockManager.acquire(user_id)``.
    """
    active_revoke = revoke_fn if revoke_fn is not None else revoke_google_token
    cancelled_tasks = await purge_user_runtime_and_external_state(
        user_id=user_id,
        db=db,
        settings=settings,
        bot=getattr(context, "bot", None),
        bot_data=getattr(context, "bot_data", None),
        revoke_token_fn=active_revoke,
        clear_commands=not preserve_admin_role,
    )
    if preserve_admin_role:
        media_paths = await db.reset_user_personal_data(user_id)
        deleted = True
    else:
        deleted, media_paths = await db.delete_user_completely(user_id)
    cleanup_user_media_paths(media_paths, settings, user_id)
    return deleted, cancelled_tasks, media_paths


async def handle_privacy_callback(
    *,
    query: Any,
    target: str,
    user_id: int,
    settings: Settings,
    db: Database,
    i18n: I18nLike,
) -> None:
    """Handle ``privacy:accept`` callback to record consent and issue the OAuth link."""
    if target != "accept":
        return
    await db.mark_privacy_accepted(user_id)
    google_url = await build_authorization_url(settings, db, user_id)
    await edit_query_message_safe(
        query,
        text=i18n.msg("auth.instructions", google_url=html.escape(google_url)),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def handle_deldata_callback(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    target: str,
    active_user: UserRecord,
    settings: Settings,
    db: Database,
    i18n: I18nLike,
) -> None:
    """Handle ``deldata:cancel`` and ``deldata:confirm`` inline callbacks."""
    if target == "cancel":
        await edit_query_message_safe(query, text=i18n.msg("delete_data.cancelled"))
        return
    if target != "confirm":
        return
    is_admin_role = active_user.role == "admin"
    await offboard_user(
        user_id=active_user.telegram_user_id,
        context=context,
        db=db,
        settings=settings,
        preserve_admin_role=is_admin_role,
    )
    done_key = "delete_data.done_admin" if is_admin_role else "delete_data.done_member"
    await edit_query_message_safe(query, text=i18n.msg(done_key))
