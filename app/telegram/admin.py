from __future__ import annotations

import html
import logging
import re
from typing import TYPE_CHECKING, Any

from telegram import BotCommandScopeChat, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.db import Database, UserRecord
from app.guide import GuideArtifact, GuideService, build_forwardable_invite_caption
from app.i18n.service import I18nService, UserI18nView, normalize_language_code
from app.oauth_server import revoke_google_token
from app.telegram.media import (
    cleanup_media_files as _cleanup_media_files,
)
from app.telegram.media import (
    cleanup_user_media_dir as _cleanup_user_media_dir,
)

if TYPE_CHECKING:
    from app.telegram.retry_queue import RetryQueueService

logger = logging.getLogger(__name__)

INVITE_START_PREFIX = "inv_"
_START_INVITE_RE = re.compile(r"^/start(?:@\w+)?\s+inv_([^\s]+)\s*$", re.IGNORECASE)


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
    display_name = (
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
    await db.touch_user_identity(
        tg_user.id,
        username=getattr(tg_user, "username", None),
        display_name=display_name,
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


async def sync_user_commands(
    bot: Any,
    telegram_user_id: int,
    *,
    is_admin_user: bool,
    i18n: I18nService | UserI18nView,
) -> None:
    """Register per-user BotCommandScopeChat menu, exposing admin commands only to the admin."""
    if not hasattr(bot, "set_my_commands"):
        return
    commands = i18n.bot_commands(is_admin=is_admin_user)
    try:
        await bot.set_my_commands(
            commands,
            scope=BotCommandScopeChat(chat_id=telegram_user_id),
        )
    except Exception as exc:
        logger.warning(
            "Could not register scoped Telegram bot commands for user %s: %s",
            telegram_user_id,
            exc,
        )


def _format_tg_identity(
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


def _parse_invite_args(args: list[str] | None) -> tuple[str, str | None, bool]:
    """Parse optional ``--lang <locale>`` and ``--no-guide`` flags alongside invite label."""
    if not args:
        return "", None, True

    requested_lang: str | None = None
    attach_guide = True
    label_parts: list[str] = []
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--no-guide":
            attach_guide = False
        elif token == "--lang":
            if idx + 1 >= len(args):
                raise ValueError("Missing locale after --lang.")
            idx += 1
            requested_lang = normalize_language_code(args[idx])
        elif token.startswith("--lang="):
            raw_lang = token.removeprefix("--lang=")
            requested_lang = normalize_language_code(raw_lang)
        else:
            label_parts.append(token)
        idx += 1

    label = " ".join(label_parts).strip()[:64]
    return label, requested_lang, attach_guide


def _resolve_guide_service(context: ContextTypes.DEFAULT_TYPE, settings: Settings) -> GuideService:
    """Return shared ``GuideService`` from ``bot_data``, creating one lazily if omitted."""
    bot_data = getattr(context, "bot_data", None)
    if isinstance(bot_data, dict):
        existing = bot_data.get("guide_service")
        if isinstance(existing, GuideService):
            return existing
        i18n = bot_data.get("i18n")
        service = GuideService(
            settings.i18n_locales_dir,
            settings,
            i18n=i18n if isinstance(i18n, I18nService) else None,
        )
        bot_data["guide_service"] = service
        return service
    return GuideService(settings.i18n_locales_dir, settings)


async def _send_invite_guide_pdf(
    message: Any,
    *,
    guide_service: GuideService,
    artifact: GuideArtifact,
    caption: str,
) -> None:
    """Deliver onboarding guide PDF reusing an in-memory Telegram ``file_id`` when available."""
    cached_file_id = guide_service.get_cached_file_id(
        content_hash=artifact.content_hash,
        locale=artifact.locale,
    )
    if cached_file_id:
        try:
            await message.reply_document(
                document=cached_file_id,
                caption=caption,
                parse_mode="HTML",
            )
            return
        except TelegramError as exc:
            logger.warning(
                "Cached Telegram file_id failed for guide locale=%s (%s); re-uploading PDF bytes.",
                artifact.locale,
                exc,
            )
            guide_service.invalidate_cached_file_id(
                content_hash=artifact.content_hash,
                locale=artifact.locale,
            )

    sent = await message.reply_document(
        document=artifact.pdf_bytes,
        filename=artifact.filename,
        caption=caption,
        parse_mode="HTML",
    )
    doc = getattr(sent, "document", None)
    file_id = getattr(doc, "file_id", None)
    if isinstance(file_id, str) and file_id:
        guide_service.set_cached_file_id(
            content_hash=artifact.content_hash,
            locale=artifact.locale,
            telegram_file_id=file_id,
        )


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

    display_name = (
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
                identity = _format_tg_identity(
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
                            f"👤 {identity}"
                            f"{label_line}\n"
                            f"👥 <b>Capacity:</b> {total_users}/{settings.max_users}"
                        ),
                        parse_mode="HTML",
                    )
                except Exception as exc:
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

    # Uniform message for invalid, expired, or already-used tokens (prevents token oracle)
    await update.message.reply_text(
        "⚠️ This invite link is invalid, expired, or has already been used. "
        "Please request a new invite from the administrator."
    )
    return True


async def cmd_invite(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: generate a single-use invite deep-link and forwardable guide PDF."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    user = await get_authorized_user(update, db)
    if not is_admin(user, settings) or not update.message:
        return

    assert user is not None
    try:
        label, requested_lang, attach_guide = _parse_invite_args(getattr(context, "args", None))
    except ValueError:
        await update.message.reply_html(
            "⚠️ <b>Invalid invite option.</b>\n"
            "Usage: <code>/invite [--lang &lt;locale&gt;] [--no-guide] [label]</code>\n"
            "Example: <code>/invite --lang pt-BR Maria</code>"
        )
        return

    total_users = await db.count_users()
    if total_users >= settings.max_users:
        await update.message.reply_html(
            f"⛔ <b>User limit reached ({total_users}/{settings.max_users}).</b>\n"
            "Revoke an inactive user with <code>/revoke &lt;telegram_user_id&gt;</code> "
            "before creating new invites."
        )
        return

    raw_token, invite = await db.create_invite_token(
        created_by=user.telegram_user_id,
        label=label,
        ttl_days=settings.invite_ttl_days,
    )

    bot = context.bot
    bot_username = getattr(bot, "username", None)
    if not bot_username and hasattr(bot, "get_me"):
        me = await bot.get_me()
        bot_username = getattr(me, "username", None)
    invite_url = f"https://t.me/{bot_username or 'bot'}?start={INVITE_START_PREFIX}{raw_token}"

    logger.info(
        "Admin %s created invite token_hash=%s has_label=%s",
        user.telegram_user_id,
        invite.token_hash[:8],
        bool(invite.label),
    )

    label_line = f"🏷️ <b>Label:</b> {html.escape(invite.label)}\n" if invite.label else ""
    expires_str = invite.expires_at.strftime("%Y-%m-%d %H:%M UTC")
    await update.message.reply_html(
        "🎟️ <b>Single-Use Invite Link</b>\n"
        f"{label_line}"
        f"🔗 <code>{html.escape(invite_url)}</code>\n\n"
        f"⏳ <b>Expires:</b> <code>{expires_str}</code> ({settings.invite_ttl_days} days)\n"
        f"👥 <b>Active users:</b> {total_users}/{settings.max_users}",
        disable_web_page_preview=True,
    )

    if attach_guide and hasattr(update.message, "reply_document"):
        guide_service = _resolve_guide_service(context, settings)
        target_locale = requested_lang or user.language_code or "en-US"
        target_lang_name = None if requested_lang else user.language_name
        requester_llm = await db.get_user_llm_config(user.telegram_user_id)

        chat = getattr(update.message, "chat", None)
        if (
            target_locale
            and not guide_service.has_cached_guide(target_locale)
            and requester_llm is not None
            and chat is not None
            and hasattr(chat, "send_action")
        ):
            try:
                await chat.send_action(ChatAction.UPLOAD_DOCUMENT)
            except TelegramError:
                pass

        try:
            artifact = await guide_service.get_or_build(
                target_locale,
                language_name=target_lang_name,
                llm_config=requester_llm,
            )
            caption = build_forwardable_invite_caption(
                artifact,
                invite_url=invite_url,
                invite_ttl_days=settings.invite_ttl_days,
            )
            await _send_invite_guide_pdf(
                update.message,
                guide_service=guide_service,
                artifact=artifact,
                caption=caption,
            )
        except Exception as exc:
            logger.warning(
                "Failed to deliver onboarding guide PDF for locale=%s: %s",
                target_locale,
                exc.__class__.__name__,
            )


async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: list authorized users and pending invite count."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    user = await get_authorized_user(update, db)
    if not is_admin(user, settings) or not update.message:
        return

    users = await db.list_users()
    pending_invites = await db.count_pending_invites()
    lines: list[str] = [
        f"👥 <b>Authorized Users ({len(users)}/{settings.max_users})</b>",
        f"🎟️ <b>Pending invites:</b> {pending_invites}",
        "",
    ]

    for item in users:
        role_badge = "🛡️ Admin" if item.role == "admin" else "👤 Member"
        identity = _format_tg_identity(
            telegram_user_id=item.telegram_user_id,
            display_name=item.display_name,
            username=item.username,
        )
        lang_tz = (
            f"{html.escape(item.language_code)} | {html.escape(item.iana_timezone)}"
            if item.language_code and item.iana_timezone
            else "onboarding pending"
        )
        lines.append(f"• {role_badge} — {identity}\n  🌐 {lang_tz}")

    lines.append("\n<i>To remove a member:</i> <code>/revoke &lt;telegram_user_id&gt;</code>")
    await update.message.reply_html("\n".join(lines))


async def cmd_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: revoke a member's access and purge all their data."""
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    user = await get_authorized_user(update, db)
    if not is_admin(user, settings) or not update.message:
        return

    if not context.args or len(context.args) != 1:
        await update.message.reply_html("Usage: <code>/revoke &lt;telegram_user_id&gt;</code>")
        return

    try:
        target_id = int(context.args[0].strip())
    except ValueError:
        await update.message.reply_text("⚠️ Invalid Telegram user ID. Provide a numeric ID.")
        return

    if target_id <= 0:
        await update.message.reply_text("⚠️ Invalid Telegram user ID.")
        return

    if target_id == settings.admin_telegram_user_id:
        await update.message.reply_text("⛔ You cannot revoke the administrator account.")
        return

    target_user = await db.get_user(target_id)
    if target_user is None:
        await update.message.reply_html(f"ℹ️ User <code>{target_id}</code> is not registered.")
        return

    retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")
    cancelled_tasks = retry_queue.cancel_all_for_user(target_id) if retry_queue else 0

    target_tokens = await db.get_oauth_tokens(target_id)
    if target_tokens is not None:
        await revoke_google_token(target_tokens.refresh_token or target_tokens.access_token)

    deleted, media_paths = await db.delete_user_completely(target_id)
    if media_paths:
        _cleanup_media_files(media_paths, settings.media_cache_dir)
    _cleanup_user_media_dir(settings.media_cache_dir, target_id)

    bot = getattr(context, "bot", None)
    if bot is not None and hasattr(bot, "delete_my_commands"):
        try:
            await bot.delete_my_commands(scope=BotCommandScopeChat(chat_id=target_id))
        except Exception as exc:
            logger.warning(
                "Failed to clear BotCommandScopeChat for revoked user %s: %s", target_id, exc
            )

    logger.info(
        "Admin %s revoked user %s (deleted=%s, cancelled_retries=%s, removed_media=%s)",
        user.telegram_user_id if user else settings.admin_telegram_user_id,
        target_id,
        deleted,
        cancelled_tasks,
        len(media_paths),
    )
    await update.message.reply_html(
        f"🗑️ Access revoked and all data purged for user <code>{target_id}</code>."
    )
