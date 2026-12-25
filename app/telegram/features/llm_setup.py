"""BYOK LLM setup and management feature (/llm command, llm:* callbacks, and key/tier capture)."""

from __future__ import annotations

import html
import logging
from typing import Literal

from pydantic import SecretStr, ValidationError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from app.ai.factory import validate_provider_api_key
from app.ai.providers import (
    PROVIDER_PRESETS,
    AllowedProvider,
    KeyValidationStatus,
    UserLLMConfig,
)
from app.db import Database, UserRecord
from app.telegram.auth import get_authorized_user
from app.telegram.concurrency import get_user_locks
from app.telegram.messaging import answer_callback_safe, edit_query_message_safe
from app.telegram.state import (
    LLM_SETUP_STATES_KEY,
    LlmSetupState,
    clear_conflicting_text_states,
    clear_llm_setup_state,
    get_llm_setup_state,
    has_active_llm_setup_state,
    set_llm_setup_state,
    start_onboarding_state,
)

logger = logging.getLogger(__name__)

ModelTier = Literal["default", "fast", "coach", "fallbacks"]
_MODEL_TIERS: dict[str, ModelTier] = {
    "default": "default",
    "fast": "fast",
    "coach": "coach",
    "fallbacks": "fallbacks",
}


def build_provider_selection_keyboard(*, show_back: bool = False) -> InlineKeyboardMarkup:
    """Build inline buttons for the SSRF-safe allowlisted LLM providers."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"⭐ {PROVIDER_PRESETS[AllowedProvider.GOOGLE].display_name}",
                callback_data="llm:pick:google",
            )
        ],
        [
            InlineKeyboardButton(
                PROVIDER_PRESETS[AllowedProvider.OPENAI].display_name,
                callback_data="llm:pick:openai",
            ),
            InlineKeyboardButton(
                PROVIDER_PRESETS[AllowedProvider.ANTHROPIC].display_name,
                callback_data="llm:pick:anthropic",
            ),
        ],
        [
            InlineKeyboardButton(
                PROVIDER_PRESETS[AllowedProvider.OPENROUTER].display_name,
                callback_data="llm:pick:openrouter",
            ),
            InlineKeyboardButton(
                PROVIDER_PRESETS[AllowedProvider.GROQ].display_name,
                callback_data="llm:pick:groq",
            ),
        ],
        [
            InlineKeyboardButton(
                PROVIDER_PRESETS[AllowedProvider.MISTRAL].display_name,
                callback_data="llm:pick:mistral",
            )
        ],
    ]
    if show_back:
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="llm:back")])
    return InlineKeyboardMarkup(rows)


def build_llm_panel_keyboard() -> InlineKeyboardMarkup:
    """Build the management keyboard for an already-configured BYOK user."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔑 Change Key / Provider", callback_data="llm:change"),
                InlineKeyboardButton("🎛️ Customize Models", callback_data="llm:models"),
            ],
            [InlineKeyboardButton("🗑️ Remove Key", callback_data="llm:delete_ask")],
        ]
    )


def build_models_keyboard() -> InlineKeyboardMarkup:
    """Build the submenu keyboard for optional tier customization and preset reset."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("DEFAULT", callback_data="llm:tier:default"),
                InlineKeyboardButton("FAST", callback_data="llm:tier:fast"),
                InlineKeyboardButton("COACH", callback_data="llm:tier:coach"),
            ],
            [
                InlineKeyboardButton("FALLBACKS", callback_data="llm:tier:fallbacks"),
                InlineKeyboardButton("↩️ Reset Presets", callback_data="llm:reset"),
            ],
            [InlineKeyboardButton("⬅️ Back", callback_data="llm:back")],
        ]
    )


def format_llm_panel_html(config: UserLLMConfig) -> str:
    """Format the user's current BYOK LLM configuration safely in Telegram HTML."""
    preset = PROVIDER_PRESETS[config.provider]
    fallbacks = ", ".join(config.fallback_models) if config.fallback_models else "none"
    return (
        "🤖 <b>Your AI Provider Settings (BYOK)</b>\n\n"
        f"• <b>Provider:</b> {html.escape(preset.display_name)}\n"
        f"• <b>API Key:</b> <code>{html.escape(config.masked_api_key)}</code>\n"
        f"• <b>DEFAULT (meals):</b> <code>{html.escape(config.default_model)}</code>\n"
        f"• <b>FAST (routing/i18n):</b> <code>{html.escape(config.fast_model)}</code>\n"
        f"• <b>COACH (chat/summary):</b> <code>{html.escape(config.coach_model)}</code>\n"
        f"• <b>FALLBACKS:</b> <code>{html.escape(fallbacks)}</code>\n\n"
        "<i>Your key is encrypted at rest and never shared with other users.</i>"
    )


async def render_llm_entry_view(
    db: Database,
    user_id: int,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the shared /llm entry panel used by /llm, llm:back, and prof:llm."""
    existing = await db.get_user_llm_config(user_id)
    if existing is None:
        return (
            "🤖 <b>Configure Your AI Provider (BYOK)</b>\n\n"
            "Select an official cloud provider below.\n"
            "<i>Tip: <b>Google Gemini (Free Tier)</b> works without a credit card via Google AI Studio.</i>",
            build_provider_selection_keyboard(show_back=False),
        )
    return format_llm_panel_html(existing), build_llm_panel_keyboard()


def _is_cancel_command(text: str) -> bool:
    """Return True when ``text`` is ``/cancel`` (optionally ``@botname``) or ``cancel``."""
    cleaned = text.strip()
    if not cleaned:
        return False
    first = cleaned.split(maxsplit=1)[0].lower()
    return first.split("@", 1)[0] in ("/cancel", "cancel")


def _update_tier_config(existing: UserLLMConfig, tier: ModelTier, raw_text: str) -> UserLLMConfig:
    """Return a re-validated UserLLMConfig with a single tier updated."""
    api_key = SecretStr(existing.api_key.get_secret_value())
    default_model = existing.default_model
    fast_model = existing.fast_model
    coach_model = existing.coach_model
    fallback_models = list(existing.fallback_models)
    if tier == "fallbacks":
        fallback_models = (
            []
            if raw_text.lower() in ("none", "clear", "-")
            else [item.strip() for item in raw_text.split(",") if item.strip()]
        )
    elif tier == "default":
        default_model = raw_text
    elif tier == "fast":
        fast_model = raw_text
    else:
        coach_model = raw_text
    return UserLLMConfig(
        provider=existing.provider,
        api_key=api_key,
        default_model=default_model,
        fast_model=fast_model,
        coach_model=coach_model,
        fallback_models=fallback_models,
    )


async def cmd_llm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /llm to configure, inspect, customize, or remove the user's BYOK LLM provider."""
    db: Database = context.bot_data["db"]
    user = await get_authorized_user(update, db)
    if user is None or not update.message:
        return
    user_id = user.telegram_user_id
    async with get_user_locks(context.bot_data).acquire(user_id):
        if await db.get_user(user_id) is None:
            return
        clear_llm_setup_state(context.bot_data, user_id)
        clear_conflicting_text_states(context.bot_data, user_id, keep=LLM_SETUP_STATES_KEY)
        panel_html, keyboard = await render_llm_entry_view(db, user_id)
    await update.message.reply_html(panel_html, reply_markup=keyboard)


async def handle_llm_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    active_user: UserRecord | None = None,
) -> bool:
    """Handle 'llm:*' inline button callbacks for the authenticated user."""
    query = update.callback_query
    if not query or not query.data or not query.data.startswith("llm:"):
        return False

    db: Database = context.bot_data["db"]
    user = active_user if active_user is not None else await get_authorized_user(update, db)
    if user is None:
        await answer_callback_safe(query, "Unauthorized access.", show_alert=True)
        return True

    await answer_callback_safe(query)
    user_id = user.telegram_user_id
    parts = query.data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    async with get_user_locks(context.bot_data).acquire(user_id):
        if await db.get_user(user_id) is None:
            return True

        if action == "pick" and len(parts) == 3:
            try:
                provider = AllowedProvider(parts[2])
            except ValueError:
                await edit_query_message_safe(query, "⚠️ Unsupported provider.")
                return True

            preset = PROVIDER_PRESETS[provider]
            clear_conflicting_text_states(context.bot_data, user_id, keep=LLM_SETUP_STATES_KEY)
            set_llm_setup_state(
                context.bot_data,
                user_id,
                LlmSetupState(stage="awaiting_key", provider=provider),
            )
            await edit_query_message_safe(
                query,
                text=(
                    f"🔑 <b>{html.escape(preset.display_name)}</b>\n\n"
                    f"Send your API key as a text message now ({html.escape(preset.hint)}).\n"
                    "🔒 <i>Your message will be deleted immediately after reading.</i>\n\n"
                    "Send <code>/cancel</code> to abort."
                ),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("❌ Cancel", callback_data="llm:cancel")]]
                ),
            )
            return True

        if action == "change":
            clear_llm_setup_state(context.bot_data, user_id)
            existing = await db.get_user_llm_config(user_id)
            await edit_query_message_safe(
                query,
                text="🤖 <b>Select your AI provider:</b>",
                parse_mode="HTML",
                reply_markup=build_provider_selection_keyboard(show_back=existing is not None),
            )
            return True

        if action == "back":
            clear_llm_setup_state(context.bot_data, user_id)
            panel_html, keyboard = await render_llm_entry_view(db, user_id)
            await edit_query_message_safe(
                query, text=panel_html, parse_mode="HTML", reply_markup=keyboard
            )
            return True

        if action == "cancel":
            clear_llm_setup_state(context.bot_data, user_id)
            await edit_query_message_safe(
                query, "❌ AI provider setup cancelled. Run /llm anytime."
            )
            return True

        existing = await db.get_user_llm_config(user_id)
        if existing is None:
            clear_llm_setup_state(context.bot_data, user_id)
            await edit_query_message_safe(
                query,
                text="🤖 No AI provider configured yet. Select one below:",
                parse_mode="HTML",
                reply_markup=build_provider_selection_keyboard(show_back=False),
            )
            return True

        if action == "models":
            clear_llm_setup_state(context.bot_data, user_id)
            await edit_query_message_safe(
                query,
                text=(
                    f"{format_llm_panel_html(existing)}\n\n"
                    "🎛️ <b>Select a model tier to customize or reset to presets:</b>"
                ),
                parse_mode="HTML",
                reply_markup=build_models_keyboard(),
            )
            return True

        if action == "tier" and len(parts) == 3 and (tier := _MODEL_TIERS.get(parts[2])):
            clear_conflicting_text_states(context.bot_data, user_id, keep=LLM_SETUP_STATES_KEY)
            set_llm_setup_state(
                context.bot_data,
                user_id,
                LlmSetupState(stage="editing_tier", provider=existing.provider, tier=tier),
            )
            hint = (
                "Send a comma-separated list of model names (or <code>none</code> to clear):"
                if tier == "fallbacks"
                else "Send the new model name (e.g., <code>gpt-4o-mini</code>):"
            )
            await edit_query_message_safe(
                query,
                text=(
                    f"✏️ <b>Editing {tier.upper()}</b> for "
                    f"<b>{html.escape(PROVIDER_PRESETS[existing.provider].display_name)}</b>\n\n"
                    f"{hint}\n\nSend <code>/cancel</code> to abort."
                ),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("❌ Cancel", callback_data="llm:back")]]
                ),
            )
            return True

        if action == "reset":
            reset_cfg = UserLLMConfig.from_preset(
                existing.provider, existing.api_key.get_secret_value()
            )
            await db.save_user_llm_config(user_id, reset_cfg)
            clear_llm_setup_state(context.bot_data, user_id)
            await edit_query_message_safe(
                query,
                text=f"↩️ <b>Presets restored!</b>\n\n{format_llm_panel_html(reset_cfg)}",
                parse_mode="HTML",
                reply_markup=build_llm_panel_keyboard(),
            )
            return True

        if action == "delete_ask":
            await edit_query_message_safe(
                query,
                text=(
                    "⚠️ <b>Remove your stored AI API key?</b>\n\n"
                    "Non-AI commands (<code>/today</code>, <code>/profile</code>, <code>/barcode</code>) "
                    "will keep working, but AI meal analysis and Coach chat will require <code>/llm</code> again."
                ),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "🗑️ Confirm Removal", callback_data="llm:delete_confirm"
                            ),
                            InlineKeyboardButton("⬅️ Back", callback_data="llm:back"),
                        ]
                    ]
                ),
            )
            return True

        if action == "delete_confirm":
            clear_llm_setup_state(context.bot_data, user_id)
            await db.delete_user_llm_config(user_id)
            await edit_query_message_safe(
                query,
                "🗑️ Your AI API key has been removed. Run /llm anytime to configure a new key.",
            )
            return True

    return False


async def _delete_secret_message_safe(message: object) -> bool:
    """Delete the user's Telegram message containing an API key; return True if deleted."""
    delete_fn = getattr(message, "delete", None)
    if not callable(delete_fn):
        return True
    try:
        await delete_fn()
        return True
    except TelegramError as exc:
        logger.warning(
            "Could not delete API key message from Telegram chat: %s",
            exc.__class__.__name__,
        )
        return False


async def handle_llm_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Process text input when the user is in an interactive /llm configuration step."""
    if not update.effective_user or not update.message or not update.message.text:
        return False

    user_id = update.effective_user.id
    if not has_active_llm_setup_state(context.bot_data, user_id):
        return False

    raw_text = update.message.text.strip()
    db: Database = context.bot_data["db"]

    async with get_user_locks(context.bot_data).acquire(user_id):
        if await db.get_user(user_id) is None:
            clear_llm_setup_state(context.bot_data, user_id)
            return False
        state = get_llm_setup_state(context.bot_data, user_id)
        if state is None:
            return False

        if _is_cancel_command(raw_text):
            clear_llm_setup_state(context.bot_data, user_id)
            cancel_msg = (
                "❌ Model customization cancelled."
                if state.stage == "editing_tier"
                else "❌ AI provider setup cancelled. Run /llm anytime."
            )
            await update.message.reply_text(cancel_msg)
            return True

        if raw_text.startswith("/"):
            await update.message.reply_text(
                "⚠️ Please send your value as plain text, or send /cancel to abort."
            )
            return True

        if state.stage == "awaiting_key":
            expected_provider = state.provider
            deleted = await _delete_secret_message_safe(update.message)
            manual_warning = ""
            if not deleted:
                i18n = context.bot_data.get("i18n")
                warning_text = (
                    i18n.msg("llm.delete_key_manual_warning")
                    if i18n is not None and hasattr(i18n, "msg")
                    else "⚠️ Please delete your API key message manually from this chat."
                )
                manual_warning = f"\n\n{warning_text}"

            try:
                candidate = UserLLMConfig.from_preset(expected_provider, raw_text)
            except ValidationError, ValueError:
                await update.message.reply_html(
                    "⚠️ Invalid API key format. Please send a valid non-empty API key (or /cancel)."
                    f"{manual_warning}"
                )
                return True

            validation = await validate_provider_api_key(candidate)
            current_state = get_llm_setup_state(context.bot_data, user_id)
            if (
                current_state is None
                or current_state.stage != "awaiting_key"
                or current_state.provider != expected_provider
            ):
                return True

            if validation.status == KeyValidationStatus.INVALID_KEY:
                logger.warning(
                    "Rejected invalid BYOK API key for user %s (provider=%s, detail=%s)",
                    user_id,
                    expected_provider.value,
                    validation.detail,
                )
                await update.message.reply_html(
                    "🔐 That API key was rejected by the provider (invalid or unauthorized). "
                    f"Please double-check and send a valid key (or /cancel).{manual_warning}"
                )
                return True

            await db.save_user_llm_config(user_id, candidate)
            clear_llm_setup_state(context.bot_data, user_id)

            notice = (
                "⚠️ Saved with a temporary provider warning "
                f"({html.escape(validation.detail or 'transient error')}); "
                "it may be rate-limited right now.\n\n"
                if validation.status == KeyValidationStatus.TRANSIENT_WARNING
                else "✅ <b>API key verified and encrypted!</b>\n\n"
            )
            await update.message.reply_html(
                f"{notice}{format_llm_panel_html(candidate)}{manual_warning}",
                reply_markup=build_llm_panel_keyboard(),
            )

            # Seamlessly advance new users from Step 1 (/llm) to Step 2 (language & timezone)
            user = await db.get_user(user_id)
            if user is not None and (not user.language_code or not user.iana_timezone):
                start_onboarding_state(context.bot_data, user_id, mode="initial")
                i18n = context.bot_data["i18n"]
                await update.message.reply_html(i18n.onboarding("step2_intro"))
            return True

        if state.stage == "editing_tier" and state.tier is not None:
            existing = await db.get_user_llm_config(user_id)
            if existing is None:
                clear_llm_setup_state(context.bot_data, user_id)
                await update.message.reply_text("Run /llm to configure your AI provider first.")
                return True

            try:
                updated = _update_tier_config(existing, state.tier, raw_text)
            except ValidationError, ValueError:
                await update.message.reply_text(
                    "⚠️ Invalid model name for this provider. Send a valid model ID (no URLs) or /cancel."
                )
                return True

            await db.save_user_llm_config(user_id, updated)
            clear_llm_setup_state(context.bot_data, user_id)
            await update.message.reply_html(
                f"✅ <b>Model updated!</b>\n\n{format_llm_panel_html(updated)}",
                reply_markup=build_llm_panel_keyboard(),
            )
            return True

    return False
