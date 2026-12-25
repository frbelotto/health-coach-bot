"""Inline keyboard and HTML panel builders for BYOK /llm setup and model management."""

import html
from typing import Literal

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.db import Database
from app.llm_types import PROVIDER_PRESETS, AllowedProvider, UserLLMConfig

type ModelTier = Literal["default", "fast", "coach", "fallbacks"]
MODEL_TIERS: frozendict[str, ModelTier] = frozendict(
    {
        "default": "default",
        "fast": "fast",
        "coach": "coach",
        "fallbacks": "fallbacks",
    }
)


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
