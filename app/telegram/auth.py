"""Shared authorization, identity, and Telegram command-menu helpers."""

from __future__ import annotations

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
