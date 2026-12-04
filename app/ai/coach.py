from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from pydantic import BaseModel, Field
from pydantic_ai import Agent, BinaryContent, RunContext
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelRequestPart,
    UserContent,
    UserPromptPart,
)

from app.ai.factory import build_model
from app.ai.prompts import build_coach_system_prompt
from app.config import Settings
from app.db import Database
from app.google_health.client import GoogleHealthAuthError, GoogleHealthClient
from app.google_health.queries import get_daily_summary, get_health_range_summary

OMITTED_MEDIA_PLACEHOLDER = "[Audio/media attachment omitted from history]"
logger = logging.getLogger(__name__)
_PROFILE_TEXT_CACHE: dict[tuple[str, str], str] = {}
_MAX_PROFILE_CACHE_SIZE = 64


class TranslatedProfileFields(BaseModel):
    """Structured translation of persisted user profile fields."""

    goal: str = Field(default="", description="Translated user fitness or health goal.")
    dietary_preferences: str = Field(default="", description="Translated dietary preferences.")
    restrictions: str = Field(default="", description="Translated dietary restrictions.")
    notes: str = Field(default="", description="Translated personal notes.")


def _is_english_language(language: str) -> bool:
    """Return True when the configured language is English or unset."""
    normalized = language.strip().lower()
    return (
        not normalized
        or normalized == "en"
        or normalized.startswith("en-")
        or normalized.startswith("en_")
        or normalized.startswith("english")
    )


async def translate_profile_fields(
    settings: Settings,
    *,
    goal: str,
    dietary_preferences: str,
    restrictions: str,
    notes: str,
    target_language: str,
    agent: Agent[None, TranslatedProfileFields] | None = None,
) -> TranslatedProfileFields:
    """Translate non-empty user profile fields into target_language."""
    if not any(field.strip() for field in (goal, dietary_preferences, restrictions, notes)):
        return TranslatedProfileFields()

    translator = agent or Agent(
        model=build_model(settings),
        output_type=TranslatedProfileFields,
        system_prompt=(
            "You translate short user health profile fields accurately. "
            "Translate each non-empty field into the requested target language, "
            "preserving meaning and keeping empty fields as empty strings."
        ),
        retries=1,
    )
    prompt = (
        f"Target language: {target_language}\n"
        f"goal: {goal}\n"
        f"dietary_preferences: {dietary_preferences}\n"
        f"restrictions: {restrictions}\n"
        f"notes: {notes}"
    )
    result = await translator.run(prompt)
    return result.output


async def localize_profile_message(
    settings: Settings,
    html_text: str,
    language: str,
    *,
    agent: Agent[None, str] | None = None,
) -> str:
    """Translate a Telegram HTML profile message into language with in-memory caching and English fallback."""
    if _is_english_language(language):
        return html_text

    cache_key = (language.strip().lower(), html_text)
    cached = _PROFILE_TEXT_CACHE.get(cache_key)
    if cached is not None:
        return cached

    translator = agent or Agent(
        model=build_model(settings),
        output_type=str,
        system_prompt=(
            "You translate short Telegram HTML messages accurately. "
            "Preserve all Telegram HTML tags (<b>, <i>, <code>), emojis, line breaks, "
            "and literal slash commands such as `/profile clear` verbatim. "
            "Return only the translated HTML text with no markdown code fences."
        ),
        retries=1,
    )
    try:
        result = await translator.run(
            f"Translate this Telegram HTML message into {language}:\n\n{html_text}"
        )
        translated = result.output.strip()
        if not translated:
            return html_text
    except Exception as exc:
        logger.warning("Could not localize profile message to %s: %s", language, exc)
        return html_text

    if len(_PROFILE_TEXT_CACHE) >= _MAX_PROFILE_CACHE_SIZE:
        _PROFILE_TEXT_CACHE.clear()
    _PROFILE_TEXT_CACHE[cache_key] = translated
    return translated


@dataclass(slots=True)
class CoachDeps:
    settings: Settings
    db: Database
    gh_client: GoogleHealthClient
    telegram_user_id: int


async def resolve_user_language(settings: Settings, db: Database, telegram_user_id: int) -> str:
    """Resolve the active AI language from the user profile, falling back to settings.bot_language."""
    profile = await db.get_user_profile(telegram_user_id)
    if profile and profile.preferred_language.strip():
        return profile.preferred_language.strip()
    return settings.bot_language


def create_coach_agent(
    settings: Settings,
    *,
    language: str | None = None,
) -> Agent[CoachDeps, str]:
    """Create the Pydantic AI Mini Health Coach agent with Google Health and profile tools."""
    active_language = language or settings.bot_language
    agent: Agent[CoachDeps, str] = Agent(
        model=build_model(settings, for_coach=True),
        deps_type=CoachDeps,
        output_type=str,
        system_prompt=build_coach_system_prompt(active_language),
        retries=2,
    )

    @agent.tool
    async def fetch_daily_health_data(ctx: RunContext[CoachDeps], date_iso: str = "") -> str:
        """Query real Google Health data for a specific day (YYYY-MM-DD). Uses today if empty."""
        tz = ctx.deps.settings.tz
        target = date.fromisoformat(date_iso) if date_iso.strip() else datetime.now(tz).date()
        try:
            summary = await get_daily_summary(ctx.deps.gh_client, target_date=target, tz=tz)
        except GoogleHealthAuthError as exc:
            return f"AUTHENTICATION REQUIRED: {exc}"
        return summary.model_dump_json()

    @agent.tool
    async def fetch_range_health_data(ctx: RunContext[CoachDeps], days: int = 7) -> str:
        """Query consolidated real Google Health data for the last N days (1 to 30)."""
        tz = ctx.deps.settings.tz
        clamped = min(max(days, 1), 30)
        end_d = datetime.now(tz).date()
        start_d = end_d - timedelta(days=clamped - 1)
        try:
            summary = await get_health_range_summary(
                ctx.deps.gh_client,
                start_date=start_d,
                end_date=end_d,
                tz=tz,
            )
        except GoogleHealthAuthError as exc:
            return f"AUTHENTICATION REQUIRED: {exc}"
        return summary.model_dump_json()

    @agent.tool
    async def get_user_profile_context(ctx: RunContext[CoachDeps]) -> str:
        """Read the user's optional profile (goal, dietary preferences, and restrictions)."""
        profile = await ctx.deps.db.get_user_profile(ctx.deps.telegram_user_id)
        if not profile:
            return "No personal profile configured yet."
        return (
            f"Goal: {profile.goal or 'not set'} | "
            f"Preferences: {profile.dietary_preferences or 'not set'} | "
            f"Restrictions: {profile.restrictions or 'none'} | "
            f"Notes: {profile.notes or '-'}"
        )

    @agent.tool
    async def update_user_profile_context(
        ctx: RunContext[CoachDeps],
        goal: str | None = None,
        dietary_preferences: str | None = None,
        restrictions: str | None = None,
        notes: str | None = None,
    ) -> str:
        """Update the user's optional profile in SQLite (goal, preferences, restrictions, or notes)."""
        updated = await ctx.deps.db.upsert_user_profile(
            ctx.deps.telegram_user_id,
            goal=goal,
            dietary_preferences=dietary_preferences,
            restrictions=restrictions,
            notes=notes,
        )
        return (
            "Profile updated successfully: "
            f"Goal={updated.goal}, Preferences={updated.dietary_preferences}, "
            f"Restrictions={updated.restrictions}, Notes={updated.notes}"
        )

    return agent


def _trim_history(messages: list[ModelMessage], limit: int) -> list[ModelMessage]:
    """Keep only the last N messages while ensuring history starts on a valid ModelRequest."""
    if len(messages) <= limit:
        return messages
    sliced = messages[-limit:]
    while sliced and not isinstance(sliced[0], ModelRequest):
        sliced = sliced[1:]
    return sliced


def sanitize_history_for_storage(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Strip BinaryContent items from UserPromptPart before persisting coach history in SQLite."""
    sanitized: list[ModelMessage] = []
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            sanitized.append(msg)
            continue

        new_parts: list[ModelRequestPart] = []
        parts_changed = False
        for part in msg.parts:
            if isinstance(part, UserPromptPart) and not isinstance(part.content, str):
                new_content: list[UserContent] = []
                content_changed = False
                for item in part.content:
                    if isinstance(item, BinaryContent):
                        new_content.append(OMITTED_MEDIA_PLACEHOLDER)
                        content_changed = True
                    else:
                        new_content.append(item)
                if content_changed:
                    new_parts.append(replace(part, content=new_content))
                    parts_changed = True
                else:
                    new_parts.append(part)
            else:
                new_parts.append(part)

        if parts_changed:
            sanitized.append(replace(msg, parts=new_parts))
        else:
            sanitized.append(msg)

    return sanitized


async def run_coach_chat(
    deps: CoachDeps,
    *,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    agent: Agent[CoachDeps, str] | None = None,
) -> str:
    """Run a Mini Health Coach interaction while maintaining a short sanitized memory window in SQLite."""
    if agent is None:
        language = await resolve_user_language(deps.settings, deps.db, deps.telegram_user_id)
        coach = create_coach_agent(deps.settings, language=language)
    else:
        coach = agent

    raw_history = await deps.db.get_coach_messages_json(deps.telegram_user_id)
    history = (
        ModelMessagesTypeAdapter.validate_json(raw_history.encode("utf-8"))
        if raw_history
        else None
    )

    now_local = datetime.now(deps.settings.tz)
    parts: list[str | BinaryContent] = [f"[Time context: {now_local.isoformat()}]"]
    if text:
        parts.append(text)
    if audio_bytes:
        parts.append(BinaryContent(data=audio_bytes, media_type=audio_media_type))

    result = await coach.run(parts, deps=deps, message_history=history)
    trimmed = _trim_history(result.all_messages(), deps.settings.coach_history_limit)
    sanitized = sanitize_history_for_storage(trimmed)
    serialized = ModelMessagesTypeAdapter.dump_json(sanitized).decode("utf-8")
    await deps.db.save_coach_messages_json(deps.telegram_user_id, serialized)
    return result.output


async def generate_weekly_summary_text(
    deps: CoachDeps,
    agent: Agent[CoachDeps, str] | None = None,
) -> str:
    """Generate a weekly summary consolidating nutrition, hydration, exercise, and sleep."""
    if agent is None:
        language = await resolve_user_language(deps.settings, deps.db, deps.telegram_user_id)
        coach = create_coach_agent(deps.settings, language=language)
    else:
        coach = agent

    tz = deps.settings.tz
    end_d = datetime.now(tz).date()
    start_d = end_d - timedelta(days=6)

    prompt = (
        f"Generate my weekly health summary from {start_d.isoformat()} to {end_d.isoformat()}. "
        "Query the real data from the last 7 days and my profile (if available). "
        "Highlight trends in nutrition (calories/protein), hydration, exercise/steps, and sleep, "
        "and give 2 to 3 practical, realistic suggestions for next week."
    )
    result = await coach.run(prompt, deps=deps)
    return result.output
