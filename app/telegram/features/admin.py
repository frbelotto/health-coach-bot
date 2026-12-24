"""Admin commands and callbacks: /invite, /users, /revoke, and /announce."""

from __future__ import annotations

import html
import logging
import re
import uuid
from datetime import datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.config import Settings
from app.db import Database, UserRecord
from app.i18n.invite_guide import InviteGuideService
from app.i18n.service import normalize_language_code
from app.telegram.announcements import (
    ADMIN_ANNOUNCE_DRAFTS_KEY,
    ADMIN_ANNOUNCE_MAX_LENGTH,
    ADMIN_ANNOUNCE_STATES_KEY,
    AdminAnnouncementDraft,
    broadcast_admin_announcement,
    classify_announce_recipients,
    get_announce_queue_status,
)
from app.telegram.auth import (
    INVITE_START_PREFIX,
    format_tg_identity,
    is_admin,
    require_admin_message,
)
from app.telegram.concurrency import get_user_locks
from app.telegram.deps import I18nLike
from app.telegram.features.account import offboard_user
from app.telegram.messaging import (
    answer_callback_safe,
    edit_query_message_safe,
    reply_html_safe,
)
from app.telegram.state import (
    ANNOUNCE_STATE_TTL,
    clear_conflicting_text_states,
    get_ephemeral_state,
    pop_ephemeral_state,
    set_ephemeral_state,
)

logger = logging.getLogger(__name__)
_PROCESSING_ANNOUNCE_SENTINEL = object()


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
            requested_lang = normalize_language_code(token.removeprefix("--lang="))
        else:
            label_parts.append(token)
        idx += 1
    return " ".join(label_parts).strip()[:64], requested_lang, attach_guide


def _resolve_invite_guide_service(
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
) -> InviteGuideService:
    """Return shared ``InviteGuideService`` from ``bot_data``, creating one lazily if omitted."""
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
    """Format an admin-only notice for English fallback or guide delivery failure."""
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


async def cmd_invite(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: generate a single-use invite deep-link and forwardable onboarding guide."""
    auth = await require_admin_message(update, context)
    if auth is None or not update.message:
        return
    user, settings, db = auth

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
            except TelegramError as exc:
                logger.debug("Ignoring typing error during /invite guide rendering: %s", exc)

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
    auth = await require_admin_message(update, context)
    if auth is None or not update.message:
        return
    _user, settings, db = auth

    users = await db.list_users()
    pending_invites = await db.count_pending_invites()
    lines: list[str] = [
        f"👥 <b>Authorized Users ({len(users)}/{settings.max_users})</b>",
        f"🎟️ <b>Pending invites:</b> {pending_invites}",
        "",
    ]
    for item in users:
        role_badge = "🛡️ Admin" if item.role == "admin" else "👤 Member"
        identity = format_tg_identity(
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
    chunks: list[str] = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > 4096 and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    for chunk in chunks:
        await reply_html_safe(update.message, chunk)


async def cmd_revoke(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: revoke a member's access and purge all their data."""
    auth = await require_admin_message(update, context)
    if auth is None or not update.message:
        return
    user, settings, db = auth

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
        deleted, cancelled_tasks, media_paths = await offboard_user(
            user_id=target_id,
            context=context,
            db=db,
            settings=settings,
            preserve_admin_role=False,
        )
    user_locks.discard(target_id)

    logger.info(
        "Admin %s revoked user %s (deleted=%s, cancelled_retries=%s, removed_media=%s)",
        user.telegram_user_id,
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
    """Create an ephemeral admin broadcast draft and render an instant confirmation preview."""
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
    """Admin-only: preview and broadcast operational notices or inspect queue status."""
    auth = await require_admin_message(update, context)
    if auth is None or not update.message:
        return
    user, _settings, db = auth

    raw_full = (update.message.text or "").strip()
    trailing = re.sub(r"^/announce(?:@\w+)?\s*", "", raw_full, count=1, flags=re.IGNORECASE).strip()

    if trailing.lower() == "status":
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

    async with get_user_locks(context.bot_data).acquire(user.telegram_user_id):
        announce_states: dict[int, Any] = context.bot_data.setdefault(ADMIN_ANNOUNCE_STATES_KEY, {})
        if not trailing:
            clear_conflicting_text_states(
                context.bot_data, user.telegram_user_id, keep=ADMIN_ANNOUNCE_STATES_KEY
            )
            set_ephemeral_state(
                announce_states, user.telegram_user_id, True, ttl=ANNOUNCE_STATE_TTL
            )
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


async def handle_announce_callback(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    target: str,
    active_user: UserRecord,
    settings: Settings,
    db: Database,
    i18n: I18nLike,
) -> None:
    """Handle ``ann:confirm:<id>`` and ``ann:cancel:<id>`` callbacks."""
    if not is_admin(active_user, settings):
        await edit_query_message_safe(query, text=i18n.msg("callbacks.unauthorized"))
        return
    user_id = active_user.telegram_user_id
    sub_action, _, draft_id = target.partition(":")
    drafts: dict[str, Any] = context.bot_data.setdefault(ADMIN_ANNOUNCE_DRAFTS_KEY, {})
    existing_draft = drafts.get(draft_id)
    if existing_draft is _PROCESSING_ANNOUNCE_SENTINEL:
        await answer_callback_safe(query)
        return
    draft: AdminAnnouncementDraft | None = drafts.pop(draft_id, None)
    if sub_action == "cancel":
        await edit_query_message_safe(
            query, text="❌ Admin broadcast cancelled.", reply_markup=None
        )
        return
    if sub_action != "confirm":
        return
    if draft is None or draft.admin_user_id != user_id or draft.is_expired:
        await edit_query_message_safe(
            query,
            text="⏳ This broadcast preview has expired. Run /announce again.",
            reply_markup=None,
        )
        return
    drafts[draft_id] = _PROCESSING_ANNOUNCE_SENTINEL
    try:
        await edit_query_message_safe(
            query,
            text="⏳ Translating and delivering announcement...",
            reply_markup=None,
        )
        stats = await broadcast_admin_announcement(
            context.bot,
            db,
            admin_user_id=user_id,
            raw_text=draft.raw_text,
            bot_data=context.bot_data,
        )
    finally:
        if drafts.get(draft_id) is _PROCESSING_ANNOUNCE_SENTINEL:
            drafts.pop(draft_id, None)
    loc_info = ""
    if stats.translated_locales:
        loc_info += "\n🌐 <b>Translated:</b> " + ", ".join(
            f"<code>{html.escape(c)}</code>" for c in stats.translated_locales
        )
    if stats.fallback_locales:
        loc_info += "\n📝 <b>Original text fallback:</b> " + ", ".join(
            f"<code>{html.escape(c)}</code>" for c in stats.fallback_locales
        )
    await edit_query_message_safe(
        query,
        text=(
            "📢 <b>Admin Broadcast Processed</b>\n\n"
            f"• <b>Sent now:</b> {stats.sent}\n"
            f"• <b>Queued for 09:00 local:</b> {stats.queued}\n"
            f"• <b>Skipped (24h cooldown):</b> {stats.skipped_cooldown}\n"
            f"• <b>Blocked/deactivated:</b> {stats.blocked}\n"
            f"• <b>Failed:</b> {stats.failed}"
            f"{loc_info}"
        ),
        parse_mode="HTML",
    )


async def handle_announce_text_capture(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    user: UserRecord,
    text: str,
) -> bool:
    """Capture admin announcement draft text when awaiting ``/announce`` input."""
    assert update.message
    user_id = user.telegram_user_id
    announce_states = context.bot_data.get(ADMIN_ANNOUNCE_STATES_KEY)
    if not isinstance(announce_states, dict) or not is_admin(user, settings):
        return False
    if get_ephemeral_state(announce_states, user_id) is None:
        return False
    pop_ephemeral_state(announce_states, user_id)
    preview_html, keyboard = await build_announce_preview_and_keyboard(
        context=context, db=db, admin_user_id=user_id, raw_text=text
    )
    await reply_html_safe(update.message, preview_html, reply_markup=keyboard)
    return True
