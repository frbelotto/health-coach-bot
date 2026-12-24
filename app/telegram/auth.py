"""Shared authorization, identity, and Telegram command-menu helpers."""

from __future__ import annotations

import html
import logging
import re
from typing import TYPE_CHECKING, Any

from telegram import BotCommandScopeChat, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.db import Database, UserRecord

if TYPE_CHECKING:
    from app.i18n.service import I18nService, UserI18nView

logger = logging.getLogger(__name__)

INVITE_START_PREFIX = "inv_"
_START_INVITE_RE = re.compile(r"^/start(?:@\w+)?\s+inv_([^\s]+)\s*$", re.IGNORECASE)


def extract_display_name(tg_user: Any) -> str | None:
    """Build a display name from a Telegram user object's first/last name fields."""
    return (
        " ".join(
            part
            for part in (
                getattr(tg_user, "first_name", None),
                getattr(tg_user, "last_name", None),
            )
            if part
        ).strip()
        or None
    )


def extract_invite_token(text_or_args: str | list[str] | None) -> str | None:
    """Extract raw invite token from '/start inv_<token>' text or CommandHandler args."""
    if text_or_args is None:
        return None
    if isinstance(text_or_args, list):
        if not text_or_args:
            return None
        first = text_or_args[0].strip()
        if first.startswith(INVITE_START_PREFIX) and len(first) > len(INVITE_START_PREFIX):
            return first.removeprefix(INVITE_START_PREFIX)
        return None
    match = _START_INVITE_RE.match(text_or_args.strip())
    if not match:
        return None
    return match.group(1).strip() or None


async def get_authorized_user(update: Update, db: Database) -> UserRecord | None:
    """Return the active UserRecord for the Telegram sender, or None if unauthorized."""
    tg_user = update.effective_user
    if not tg_user:
        return None
    user = await db.get_user(tg_user.id)
    if user is None:
        return None
    await db.touch_user_identity(
        tg_user.id,
        username=getattr(tg_user, "username", None),
        display_name=extract_display_name(tg_user),
    )
    return user


def is_admin(user: UserRecord | None, settings: Settings) -> bool:
    """Return True when the user is the configured administrator."""
    return bool(
        user is not None
        and settings.admin_telegram_user_id > 0
        and user.telegram_user_id == settings.admin_telegram_user_id
        and user.role == "admin"
    )


async def require_admin_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[UserRecord, Settings, Database] | None:
    """Authorize an admin command update with a message target, or return None."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    user = await get_authorized_user(update, db)
    if user is None or not is_admin(user, settings) or not update.message:
        return None
    return user, settings, db


async def sync_user_commands(
    bot: Any,
    telegram_user_id: int,
    *,
    is_admin_user: bool,
    i18n: I18nService | UserI18nView,
) -> bool:
    """Register per-user BotCommandScopeChat menu, exposing admin commands only to the admin.

    Intent:
        Keep each user's Telegram slash-command menu localized and role-scoped
        while letting callers track whether synchronization succeeded.

    Constraints:
        - Returns ``True`` only when ``set_my_commands`` completes without error.
    """
    if not hasattr(bot, "set_my_commands"):
        return False
    commands = i18n.bot_commands(is_admin=is_admin_user)
    try:
        await bot.set_my_commands(
            commands,
            scope=BotCommandScopeChat(chat_id=telegram_user_id),
        )
        return True
    except TelegramError as exc:
        logger.warning(
            "Could not register scoped Telegram bot commands for user %s: %s",
            telegram_user_id,
            exc,
        )
        return False


def format_tg_identity(
    *,
    telegram_user_id: int,
    display_name: str | None,
    username: str | None,
) -> str:
    """Format an escaped Telegram user identity string for HTML admin messages."""
    parts: list[str] = []
    if display_name:
        parts.append(f"<b>{html.escape(display_name)}</b>")
    if username:
        parts.append(f"@{html.escape(username)}")
    parts.append(f"(<code>{telegram_user_id}</code>)")
    return " ".join(parts)


async def handle_invite_redemption(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    raw_token: str,
) -> bool:
    """Redeem an invite deep-link token. Returns True if the update was handled as an invite."""
    tg_user = update.effective_user
    if not tg_user or not update.message:
        return False

    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    i18n: I18nService = context.bot_data["i18n"]

    display_name = extract_display_name(tg_user)
    username = getattr(tg_user, "username", None)
    status, invite = await db.redeem_invite_token(
        raw_token,
        telegram_user_id=tg_user.id,
        username=username,
        display_name=display_name,
        max_users=settings.max_users,
    )
    if status == "already_member":
        return False

    if status == "ok":
        bot = getattr(context, "bot", None)
        if bot is not None:
            await sync_user_commands(bot, tg_user.id, is_admin_user=False, i18n=i18n)
            if settings.admin_telegram_user_id > 0:
                total_users = await db.count_users()
                identity = format_tg_identity(
                    telegram_user_id=tg_user.id,
                    display_name=display_name,
                    username=username,
                )
                label_line = (
                    f"\n🏷️ <b>Label:</b> {html.escape(invite.label)}"
                    if invite and invite.label
                    else ""
                )
                try:
                    await bot.send_message(
                        chat_id=settings.admin_telegram_user_id,
                        text=(
                            "🎉 <b>New user joined via invite</b>\n"
                            f"👤 {identity}{label_line}\n"
                            f"👥 <b>Capacity:</b> {total_users}/{settings.max_users}"
                        ),
                        parse_mode="HTML",
                    )
                except TelegramError as exc:
                    logger.warning("Failed to notify admin about invite redemption: %s", exc)

        await update.message.reply_html(
            "✅ <b>Invite accepted!</b> Welcome to Mini Health Coach.\n\n"
            "Send any message or command to continue setup."
        )
        return True

    if status == "limit_reached":
        await update.message.reply_text(
            "⚠️ User capacity has been reached. Please contact the administrator."
        )
        return True

    await update.message.reply_text(
        "⚠️ This invite link is invalid, expired, or has already been used. "
        "Please request a new invite from the administrator."
    )
    return True
