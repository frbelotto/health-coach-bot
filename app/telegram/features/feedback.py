"""User ``/feedback`` command with explicit confirmation and RAM-only diagnostic bundles."""

import html
import io
import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app import __version__
from app.config import Settings
from app.db import Database, UserRecord
from app.i18n.service import I18nLike
from app.observability import (
    DiagnosticsService,
    TelemetryEventType,
    TelemetryStatus,
    build_feedback_bundle,
)
from app.telegram.auth import format_tg_identity
from app.telegram.deps import authorized_user_context, get_observability_hub
from app.telegram.messaging import edit_query_message_safe, reply_html_safe, send_message_safe
from app.telegram.retry import RetryQueueService
from app.telegram.state import (
    FEEDBACK_COOLDOWN_KEY,
    FEEDBACK_DRAFT_TTL,
    FEEDBACK_DRAFTS_KEY,
    FEEDBACK_STATE_TTL,
    FEEDBACK_STATES_KEY,
    FeedbackDraft,
    clear_conflicting_text_states,
    get_ephemeral_state,
    pop_ephemeral_state,
    set_ephemeral_state,
)

logger = logging.getLogger(__name__)

MAX_FEEDBACK_LENGTH = 2000
_FEEDBACK_CMD_RE = re.compile(r"^/feedback(?:@\w+)?\s*", re.IGNORECASE)


def _cooldown_remaining_seconds(
    bot_data: dict[str, Any],
    user_id: int,
    cooldown_seconds: int,
) -> int:
    """Return remaining cooldown seconds before ``user_id`` may send another report."""
    if cooldown_seconds <= 0:
        return 0
    cooldowns = bot_data.get(FEEDBACK_COOLDOWN_KEY)
    if not isinstance(cooldowns, dict):
        return 0
    last_sent = cooldowns.get(user_id)
    if not isinstance(last_sent, datetime):
        return 0
    elapsed = (datetime.now(UTC) - last_sent).total_seconds()
    remaining = cooldown_seconds - elapsed
    return max(int(remaining + 0.999), 0) if remaining > 0 else 0


def _build_confirmation_card(
    i18n: I18nLike,
    *,
    feedback_text: str,
    draft_id: str,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render the explicit privacy confirmation notice and 2-button inline keyboard."""
    text = i18n.msg("feedback.confirm_notice", message=html.escape(feedback_text))
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    i18n.button("feedback_confirm"),
                    callback_data=f"fb:confirm:{draft_id}",
                ),
                InlineKeyboardButton(
                    i18n.button("feedback_cancel"),
                    callback_data=f"fb:cancel:{draft_id}",
                ),
            ]
        ]
    )
    return text, keyboard


async def _prepare_feedback_draft(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    user: UserRecord,
    i18n: I18nLike,
    feedback_text: str,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Validate feedback text, enforce cooldown, snapshot RAM diagnostics, and store draft."""
    settings: Settings = context.bot_data["settings"]
    cleaned = feedback_text.strip()
    if not cleaned:
        return i18n.msg("feedback.empty"), None
    if len(cleaned) > MAX_FEEDBACK_LENGTH:
        return (
            i18n.msg(
                "feedback.too_long",
                length=len(cleaned),
                max_len=MAX_FEEDBACK_LENGTH,
            ),
            None,
        )

    remaining = _cooldown_remaining_seconds(
        context.bot_data, user.telegram_user_id, settings.feedback_cooldown_seconds
    )
    if remaining > 0:
        minutes = max((remaining + 59) // 60, 1)
        return i18n.msg("feedback.cooldown", minutes=minutes), None

    diagnostics = context.bot_data.get("diagnostics")
    if isinstance(diagnostics, DiagnosticsService):
        logs, interactions = diagnostics.get_user_snapshot(user.telegram_user_id)
    else:
        logs, interactions = [], []

    llm_config = await db.get_user_llm_config(user.telegram_user_id)
    tokens = await db.get_oauth_tokens(user.telegram_user_id)
    retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")
    active_retries = (
        retry_queue.active_count_for_user(user.telegram_user_id) if retry_queue is not None else 0
    )
    byok_models = (
        {
            "default": llm_config.default_model,
            "fast": llm_config.fast_model,
            "coach": llm_config.coach_model,
            "fallbacks": list(llm_config.fallback_models),
        }
        if llm_config is not None
        else None
    )

    now = datetime.now(UTC)
    report_id = uuid.uuid4().hex[:12]
    bundle_bytes, buffers_empty = build_feedback_bundle(
        feedback_text=cleaned,
        logs=logs,
        interactions=interactions,
        app_version=__version__,
        user_locale=user.language_code,
        user_timezone=user.iana_timezone,
        byok_provider=llm_config.provider.value if llm_config is not None else None,
        byok_models=byok_models,
        coach_persona=user.coach_persona,
        coach_history_feedback_enabled=user.coach_history_feedback_enabled,
        coach_life_impact_enabled=user.coach_life_impact_enabled,
        has_custom_prompt=bool(user.coach_custom_prompt and user.coach_custom_prompt.strip()),
        google_health_connected=tokens is not None,
        active_retry_tasks=active_retries,
        report_id=report_id,
        created_at_utc=now,
    )

    drafts: dict[str, FeedbackDraft] = context.bot_data.setdefault(FEEDBACK_DRAFTS_KEY, {})
    for stale_id in [did for did, d in drafts.items() if d.is_expired]:
        drafts.pop(stale_id, None)

    draft_id = uuid.uuid4().hex[:10]
    filename = f"feedback_{user.telegram_user_id}_{now.strftime('%Y%m%d_%H%M%S')}.json"
    drafts[draft_id] = FeedbackDraft(
        draft_id=draft_id,
        telegram_user_id=user.telegram_user_id,
        feedback_text=cleaned,
        bundle_bytes=bundle_bytes,
        filename=filename,
        buffers_empty=buffers_empty,
        expires_at=now + FEEDBACK_DRAFT_TTL,
    )
    return _build_confirmation_card(i18n, feedback_text=cleaned, draft_id=draft_id)


async def cmd_feedback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start inline or interactive ``/feedback`` reporting (also available during onboarding)."""
    if not update.message:
        return
    async with authorized_user_context(update, context) as auth:
        if auth is None:
            return
        user, i18n = auth
        db: Database = context.bot_data["db"]
        raw_full = (update.message.text or "").strip()
        trailing = _FEEDBACK_CMD_RE.sub("", raw_full, count=1).strip()

        states: dict[int, Any] = context.bot_data.setdefault(FEEDBACK_STATES_KEY, {})
        if not trailing:
            clear_conflicting_text_states(
                context.bot_data, user.telegram_user_id, keep=FEEDBACK_STATES_KEY
            )
            set_ephemeral_state(states, user.telegram_user_id, True, ttl=FEEDBACK_STATE_TTL)
            await reply_html_safe(update.message, i18n.msg("feedback.prompt"))
            return

        states.pop(user.telegram_user_id, None)
        card_html, keyboard = await _prepare_feedback_draft(
            context=context,
            db=db,
            user=user,
            i18n=i18n,
            feedback_text=trailing,
        )
        await reply_html_safe(update.message, card_html, reply_markup=keyboard)


async def handle_feedback_text_capture(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    db: Database,
    user: UserRecord,
    i18n: I18nLike,
    text: str,
) -> bool:
    """Capture interactive ``/feedback`` text when the user is awaiting feedback input."""
    if update.message is None:
        return False
    states = context.bot_data.get(FEEDBACK_STATES_KEY)
    if not isinstance(states, dict):
        return False
    if get_ephemeral_state(states, user.telegram_user_id) is None:
        return False
    pop_ephemeral_state(states, user.telegram_user_id)
    card_html, keyboard = await _prepare_feedback_draft(
        context=context,
        db=db,
        user=user,
        i18n=i18n,
        feedback_text=text,
    )
    await reply_html_safe(update.message, card_html, reply_markup=keyboard)
    return True


async def _deliver_feedback_to_admin(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    db: Database,
    user: UserRecord,
    draft: FeedbackDraft,
) -> None:
    """Send escaped HTML summary and RAM-only JSON diagnostic attachment to the admin."""
    bot = context.bot
    admin_id = settings.admin_telegram_user_id
    llm_config = await db.get_user_llm_config(user.telegram_user_id)
    tokens = await db.get_oauth_tokens(user.telegram_user_id)
    retry_queue: RetryQueueService | None = context.bot_data.get("retry_queue")
    active_retries = (
        retry_queue.active_count_for_user(user.telegram_user_id) if retry_queue is not None else 0
    )

    identity = format_tg_identity(
        telegram_user_id=user.telegram_user_id,
        display_name=user.display_name,
        username=user.username,
    )
    locale_tz = f"{user.language_code or 'unset'} | {user.iana_timezone or 'unset'}"
    llm_label = (
        f"{llm_config.provider.value} ({llm_config.default_model})"
        if llm_config is not None
        else "not configured"
    )
    buffer_note = (
        "\n⚠️ <i>In-memory diagnostic buffers were empty (e.g., recent restart or no recent activity).</i>"
        if draft.buffers_empty
        else ""
    )
    summary_html = (
        "🐞 <b>User Feedback Report</b>\n"
        f"👤 {identity}\n"
        f"🌐 <b>Locale/TZ:</b> <code>{html.escape(locale_tz)}</code> • <b>v{html.escape(__version__)}</b>\n"
        f"🤖 <b>AI:</b> <code>{html.escape(llm_label)}</code>\n"
        f"🎭 <b>Coach:</b> <code>{html.escape(user.coach_persona)}</code> "
        f"(7d={int(user.coach_history_feedback_enabled)}, heni={int(user.coach_life_impact_enabled)}, "
        f"custom={int(bool(user.coach_custom_prompt))})\n"
        f"❤️ <b>Google Health:</b> <code>{'connected' if tokens is not None else 'disconnected'}</code> • "
        f"<b>Retries:</b> <code>{active_retries}</code>"
        f"{buffer_note}\n\n"
        f"<blockquote>{html.escape(draft.feedback_text)}</blockquote>"
    )
    await send_message_safe(
        bot,
        chat_id=admin_id,
        text=summary_html,
        parse_mode="HTML",
    )
    bio = io.BytesIO(draft.bundle_bytes)
    bio.name = draft.filename
    await bot.send_document(
        chat_id=admin_id,
        document=InputFile(bio, filename=draft.filename),
    )


async def handle_feedback_callback(
    *,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    target: str,
    active_user: UserRecord,
    settings: Settings,
    db: Database,
    i18n: I18nLike,
) -> None:
    """Handle single-use ``fb:confirm:<draft_id>`` and ``fb:cancel:<draft_id>`` callbacks."""
    sub_action, _, draft_id = target.partition(":")
    drafts = context.bot_data.get(FEEDBACK_DRAFTS_KEY)
    if not isinstance(drafts, dict):
        await edit_query_message_safe(query, text=i18n.msg("feedback.expired"), reply_markup=None)
        return

    draft = drafts.get(draft_id)
    if draft is None or draft.telegram_user_id != active_user.telegram_user_id or draft.is_expired:
        if draft is not None and draft.is_expired:
            drafts.pop(draft_id, None)
        await edit_query_message_safe(query, text=i18n.msg("feedback.expired"), reply_markup=None)
        return

    drafts.pop(draft_id, None)
    if sub_action == "cancel":
        await edit_query_message_safe(query, text=i18n.msg("feedback.cancelled"), reply_markup=None)
        return
    if sub_action != "confirm":
        return

    remaining = _cooldown_remaining_seconds(
        context.bot_data, active_user.telegram_user_id, settings.feedback_cooldown_seconds
    )
    if remaining > 0:
        minutes = max((remaining + 59) // 60, 1)
        await edit_query_message_safe(
            query,
            text=i18n.msg("feedback.cooldown", minutes=minutes),
            reply_markup=None,
        )
        return

    try:
        await _deliver_feedback_to_admin(
            context=context,
            settings=settings,
            db=db,
            user=active_user,
            draft=draft,
        )
    except TelegramError as exc:
        logger.warning("Failed to deliver /feedback report to admin: %s", exc.__class__.__name__)
        await edit_query_message_safe(
            query, text=i18n.msg("feedback.delivery_error"), reply_markup=None
        )
        return

    cooldowns: dict[int, datetime] = context.bot_data.setdefault(FEEDBACK_COOLDOWN_KEY, {})
    cooldowns[active_user.telegram_user_id] = datetime.now(UTC)

    hub = get_observability_hub(context.bot_data)
    if hub is not None:
        await hub.emit_telemetry(
            telegram_user_id=active_user.telegram_user_id,
            event_type=TelemetryEventType.FEEDBACK_SENT,
            status=TelemetryStatus.OK,
        )
    await edit_query_message_safe(query, text=i18n.msg("feedback.sent"), reply_markup=None)
