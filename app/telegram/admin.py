from __future__ import annotations

import html
import logging
import re
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from telegram import BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.db import Database, UserRecord
from app.i18n.invite_guide import InviteGuideService
from app.i18n.service import normalize_language_code
from app.oauth_server import revoke_google_token
from app.telegram.concurrency import get_user_locks
from app.telegram.media import (
    cleanup_media_files as _cleanup_media_files,
)
from app.telegram.media import (
    cleanup_user_media_dir as _cleanup_user_media_dir,
)
from app.telegram.progress import split_telegram_text

if TYPE_CHECKING:
    from app.i18n.service import I18nService, UserI18nView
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
    except Exception as exc:
        logger.warning(
            "Could not register scoped Telegram bot commands for user %s: %s",
            telegram_user_id,
            exc,
        )
        return False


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
    """Parse optional ``--lang <locale>`` and ``--no-guide`` flags alongside invite label.

    Intent:
        Allow admins to override the onboarding guide locale or suppress PDF
        attachment while keeping free-text invite labels ergonomic.

    Constraints:
        - Raises ``ValueError`` if ``--lang`` is missing a locale or receives an
          invalid language code.
        - Truncates labels to 64 characters.
    """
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


def _resolve_invite_guide_service(
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
) -> InviteGuideService:
    """Return shared ``InviteGuideService`` from ``bot_data``, creating one lazily if omitted.

    Intent:
        Share the in-memory localized guide cache and per-language locks across
        ``/invite`` calls while supporting lightweight test contexts.
    """
    bot_data = getattr(context, "bot_data", None)
    if isinstance(bot_data, dict):
        existing = bot_data.get("invite_guide")
        if isinstance(existing, InviteGuideService):
            return existing
        service = InviteGuideService(settings.i18n_locales_dir)
        bot_data["invite_guide"] = service
        return service
    return InviteGuideService(settings.i18n_locales_dir)


def _format_invite_guide_notice(*, target_locale: str, reason: str, fallback_sent: bool) -> str:
    """Format an admin-only notice for English fallback or guide delivery failure.

    Intent:
        Alert the admin separately whenever Message 2 falls back to English or
        fails to render/deliver, keeping Message 2 completely clean.

    Constraints:
        - Escapes all dynamic inputs for Telegram HTML safety.
        - Must never include API keys, invite tokens, or raw provider payloads.
    """
    safe_locale = html.escape(target_locale)
    safe_reason = html.escape(reason)
    if fallback_sent:
        return (
            "⚠️ <b>Admin notice (do not forward)</b>\n"
            f"Could not localize the onboarding guide to <code>{safe_locale}</code>, "
            "so the message above was sent in <b>English</b> as a fallback.\n\n"
            f"<b>Reason:</b> {safe_reason}\n"
            "<i>This English fallback was not cached — future <code>/invite</code> calls "
            "will retry translation automatically.</i>"
        )
    return (
        "⚠️ <b>Admin notice (do not forward)</b>\n"
        "The invite link above is valid, but delivering the onboarding guide for "
        f"<code>{safe_locale}</code> failed (<code>{safe_reason}</code>)."
    )


async def _reply_admin_notice(message: Any, text_html: str) -> None:
    """Send an admin-only HTML notice without letting secondary Telegram errors propagate."""
    try:
        await message.reply_html(text_html, disable_web_page_preview=True)
    except TelegramError as exc:
        logger.warning("Failed to send admin notice for invite guide: %s", exc.__class__.__name__)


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
    """Admin-only: generate a single-use invite deep-link and forwardable onboarding guide.

    Intent:
        Issue an invite token within ``max_users`` capacity and deliver an
        admin summary followed by a clean, forwardable localized HTML guide,
        alerting the admin separately whenever English fallback or guide
        delivery failure occurs.

    Constraints:
        - Guide translation or delivery failures must be logged and never abort
          delivery of the primary invite link.
        - Message 2 (the forwardable guide) must never contain admin notices or
          internal metadata; fallback alerts go in a separate Message 3.
    """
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

    if attach_guide:
        invite_guide = _resolve_invite_guide_service(context, settings)
        target_locale = requested_lang or user.language_code or "en-US"
        target_lang_name = None if requested_lang else user.language_name
        requester_llm = await db.get_user_llm_config(user.telegram_user_id)

        chat = getattr(update.message, "chat", None)
        if (
            target_locale
            and not invite_guide.has_cached_guide(target_locale)
            and requester_llm is not None
            and chat is not None
            and hasattr(chat, "send_action")
        ):
            try:
                await chat.send_action(ChatAction.TYPING)
            except TelegramError:
                pass

        try:
            guide = await invite_guide.render_invite_guide(
                locale=target_locale,
                language_name=target_lang_name,
                invite_url=invite_url,
                invite_ttl_days=settings.invite_ttl_days,
                undo_retention_days=settings.undo_retention_days,
                llm_config=requester_llm,
            )
            await update.message.reply_html(guide.html, disable_web_page_preview=True)
        except Exception as exc:
            logger.warning(
                "Failed to deliver onboarding guide message for locale=%s: %s",
                target_locale,
                exc.__class__.__name__,
            )
            await _reply_admin_notice(
                update.message,
                _format_invite_guide_notice(
                    target_locale=target_locale,
                    reason=exc.__class__.__name__,
                    fallback_sent=False,
                ),
            )
        else:
            if guide.is_fallback_english:
                await _reply_admin_notice(
                    update.message,
                    _format_invite_guide_notice(
                        target_locale=guide.locale,
                        reason=guide.fallback_reason or "Localized translation was unavailable.",
                        fallback_sent=True,
                    ),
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
    for chunk in split_telegram_text("\n".join(lines)):
        await update.message.reply_html(chunk)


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

    user_locks = get_user_locks(getattr(context, "bot_data", None))
    async with user_locks.acquire(target_id):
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

        bot_data = getattr(context, "bot_data", None)
        if isinstance(bot_data, dict):
            for state_key in (
                "weekly_time_states",
                "onboarding_states",
                "llm_setup_states",
                "lang_tz_states",
                "custom_persona_states",
                "admin_announce_states",
                "barcode_pending",
                "synced_command_hashes",
            ):
                state_map = bot_data.get(state_key)
                if isinstance(state_map, dict):
                    state_map.pop(target_id, None)

    user_locks.discard(target_id)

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


async def build_announce_preview_and_keyboard(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    admin_user_id: int,
    raw_text: str,
    now_utc: datetime | None = None,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Create an ephemeral admin broadcast draft and render an instant confirmation preview.

    Intent:
        Let the admin verify exact wording, recipient count, and target locales
        with zero LLM calls before confirming broadcast translation/delivery.
    """
    from app.telegram.announcements import (
        ADMIN_ANNOUNCE_DRAFTS_KEY,
        ADMIN_ANNOUNCE_MAX_LENGTH,
        AdminAnnouncementDraft,
        classify_announce_recipients,
    )

    if len(raw_text) > ADMIN_ANNOUNCE_MAX_LENGTH:
        i18n = context.bot_data.get("i18n")
        if i18n is not None and hasattr(i18n, "msg"):
            msg = i18n.msg(
                "announce.too_long",
                length=len(raw_text),
                max_len=ADMIN_ANNOUNCE_MAX_LENGTH,
            )
        else:
            msg = (
                f"⚠️ Announcement is too long ({len(raw_text)} chars). "
                f"Keep it under {ADMIN_ANNOUNCE_MAX_LENGTH} characters."
            )
        return msg, None

    split = await classify_announce_recipients(db, admin_user_id=admin_user_id, now_utc=now_utc)
    eligible = split.send_now + split.queue_for_business_hours
    if not eligible:
        if split.skipped_cooldown:
            return (
                "⏳ <b>Anti-spam cooldown active.</b>\n"
                f"All {len(split.skipped_cooldown)} other onboarded user(s) already received or have a queued "
                "announcement within the last 24 hours.",
                None,
            )
        return (
            "ℹ️ <b>No eligible recipients found.</b>\n"
            "Only onboarded members (excluding you) receive <code>/announce</code> broadcasts.",
            None,
        )

    locale_counts: dict[str, int] = {}
    for recipient in eligible:
        code = recipient.language_code or "en-US"
        locale_counts[code] = locale_counts.get(code, 0) + 1

    drafts: dict[str, AdminAnnouncementDraft] = context.bot_data.setdefault(
        ADMIN_ANNOUNCE_DRAFTS_KEY, {}
    )
    stale_ids = [did for did, d in drafts.items() if d.is_expired]
    for did in stale_ids:
        drafts.pop(did, None)

    draft_id = uuid.uuid4().hex[:10]
    drafts[draft_id] = AdminAnnouncementDraft(
        draft_id=draft_id,
        admin_user_id=admin_user_id,
        raw_text=raw_text,
    )

    locale_summary = ", ".join(
        f"<code>{html.escape(loc)}</code> ({cnt})" for loc, cnt in sorted(locale_counts.items())
    )
    cooldown_line = (
        f"\n⏳ <b>Skipped (24h anti-spam cooldown):</b> {len(split.skipped_cooldown)}"
        if split.skipped_cooldown
        else ""
    )
    preview_html = (
        "📢 <b>Admin Broadcast Preview</b>\n\n"
        f"<blockquote>{html.escape(raw_text)}</blockquote>\n\n"
        f"• <b>Send now (09:00–18:00 local):</b> {len(split.send_now)}\n"
        f"• <b>Queue for 09:00 local time:</b> {len(split.queue_for_business_hours)}"
        f"{cooldown_line}\n"
        f"🌐 <b>Target locales (translated on send):</b> {locale_summary}"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"✅ Confirm ({len(eligible)} user(s))",
                    callback_data=f"ann:confirm:{draft_id}",
                ),
                InlineKeyboardButton("❌ Cancel", callback_data=f"ann:cancel:{draft_id}"),
            ]
        ]
    )
    return preview_html, keyboard


async def cmd_announce(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: preview and broadcast operational notices or inspect queue status.

    Intent:
        Provide an explicit preview-and-confirm workflow for manual admin
        announcements with business-hours queueing and 24h anti-spam cooldown,
        plus ``/announce status``.

    Constraints:
        - Strictly restricted to ``is_admin(user, settings)``.
    """
    settings: Settings = context.bot_data["settings"]
    db: Database = context.bot_data["db"]
    user = await get_authorized_user(update, db)
    if not is_admin(user, settings) or not update.message:
        return

    assert user is not None
    raw_full = (update.message.text or "").strip()
    trailing = re.sub(r"^/announce(?:@\w+)?\s*", "", raw_full, count=1, flags=re.IGNORECASE).strip()

    if trailing.lower() == "status":
        from app.telegram.announcements import get_announce_queue_status

        status = await get_announce_queue_status(db, admin_user_id=user.telegram_user_id)
        await update.message.reply_html(
            "📊 <b>Admin /announce Status</b>\n\n"
            f"• <b>Other onboarded users:</b> {status.total_other_onboarded}\n"
            f"• <b>Eligible now (09:00–18:00 local):</b> {status.in_business_hours_now}\n"
            f"• <b>Eligible off-hours (would queue for 09:00 local):</b> {status.off_hours_eligible}\n"
            f"• <b>Queued for 09:00 local:</b> {status.queued_pending_count}\n"
            f"• <b>In 24h anti-spam cooldown / queued:</b> {status.in_cooldown_or_queued}"
        )
        return

    from app.telegram.announcements import ADMIN_ANNOUNCE_STATES_KEY

    announce_states: dict[int, bool] = context.bot_data.setdefault(ADMIN_ANNOUNCE_STATES_KEY, {})
    if not trailing:
        for state_key in ("custom_persona_states", "weekly_time_states", "llm_setup_states"):
            state_map = context.bot_data.get(state_key)
            if isinstance(state_map, dict):
                state_map.pop(user.telegram_user_id, None)
        announce_states[user.telegram_user_id] = True
        await update.message.reply_html(
            "📢 <b>New Admin Announcement</b>\n\n"
            "Send the announcement text now (it will be translated per recipient locale after you confirm), "
            "or send <code>/cancel</code>."
        )
        return

    announce_states.pop(user.telegram_user_id, None)
    preview_html, keyboard = await build_announce_preview_and_keyboard(
        context=context,
        db=db,
        admin_user_id=user.telegram_user_id,
        raw_text=trailing,
    )
    await update.message.reply_html(preview_html, reply_markup=keyboard)
