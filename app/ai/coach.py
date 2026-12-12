from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic_ai import Agent, BinaryContent, RunContext
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelRequestPart,
    UserContent,
    UserPromptPart,
)

from app.ai.factory import ModelRole, build_model
from app.ai.prompts import build_coach_system_prompt
from app.ai.providers import UserLLMConfig
from app.config import Settings
from app.db import Database, UserProfileRecord
from app.google_health.client import (
    GoogleHealthAuthError,
    GoogleHealthClient,
    ScopedGoogleHealthClient,
)
from app.google_health.models import WeeklyHealthSummary
from app.google_health.queries import get_daily_summary, get_health_range_summary

OMITTED_MEDIA_PLACEHOLDER = "[Audio/media attachment omitted from history]"
OMITTED_SNAPSHOT_PLACEHOLDER = "[Previous Google Health snapshot omitted from history]"
HEALTH_SNAPSHOT_PREFIX = "[Today's Google Health snapshot"
PROFILE_CONTEXT_PREFIX = "[User profile context:"
logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CoachDeps:
    settings: Settings
    llm_config: UserLLMConfig
    db: Database
    gh_client: GoogleHealthClient | ScopedGoogleHealthClient
    telegram_user_id: int
    language: str = "en-US"
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))


def _format_profile_for_prompt(profile: UserProfileRecord | None) -> str:
    if not profile:
        return "No personal profile configured yet."
    return (
        f"Goal: {profile.goal or 'not set'} | "
        f"Preferences: {profile.dietary_preferences or 'not set'} | "
        f"Restrictions: {profile.restrictions or 'none'} | "
        f"Notes: {profile.notes or '-'}"
    )


def create_coach_agent(
    llm_config: UserLLMConfig,
    *,
    language: str = "en-US",
) -> Agent[CoachDeps, str]:
    """Create the Pydantic AI Mini Health Coach agent with Google Health and profile tools."""
    active_language = language.strip() or "en-US"
    agent: Agent[CoachDeps, str] = Agent(
        model=build_model(llm_config, role=ModelRole.COACH),
        deps_type=CoachDeps,
        output_type=str,
        system_prompt=build_coach_system_prompt(active_language),
        retries=2,
    )

    @agent.tool
    async def fetch_daily_health_data(ctx: RunContext[CoachDeps], date_iso: str = "") -> str:
        """Query real Google Health data for a specific day (YYYY-MM-DD). Uses today if empty."""
        tz = ctx.deps.tz
        target = date.fromisoformat(date_iso) if date_iso.strip() else datetime.now(tz).date()
        try:
            summary = await get_daily_summary(ctx.deps.gh_client, target_date=target, tz=tz)
        except GoogleHealthAuthError as exc:
            return f"AUTHENTICATION REQUIRED: {exc}"
        return summary.model_dump_json(exclude_none=True)

    @agent.tool
    async def fetch_range_health_data(ctx: RunContext[CoachDeps], days: int = 7) -> str:
        """Query consolidated real Google Health data for the last N days (1 to 30)."""
        tz = ctx.deps.tz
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
        return summary.model_dump_json(exclude_none=True)

    @agent.tool
    async def get_user_profile_context(ctx: RunContext[CoachDeps]) -> str:
        """Read the user's optional profile (goal, dietary preferences, and restrictions)."""
        profile = await ctx.deps.db.get_user_profile(ctx.deps.telegram_user_id)
        return _format_profile_for_prompt(profile)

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


def _is_snapshot_or_profile_part(text: str) -> bool:
    return text.startswith(HEALTH_SNAPSHOT_PREFIX) or text.startswith(PROFILE_CONTEXT_PREFIX)


def sanitize_history_for_storage(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Strip BinaryContent and large pre-injected snapshots before persisting coach history in SQLite."""
    sanitized: list[ModelMessage] = []
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            sanitized.append(msg)
            continue

        new_parts: list[ModelRequestPart] = []
        parts_changed = False
        for part in msg.parts:
            if isinstance(part, UserPromptPart):
                if isinstance(part.content, str):
                    if _is_snapshot_or_profile_part(part.content):
                        new_parts.append(replace(part, content=OMITTED_SNAPSHOT_PLACEHOLDER))
                        parts_changed = True
                    else:
                        new_parts.append(part)
                else:
                    new_content: list[UserContent] = []
                    content_changed = False
                    for item in part.content:
                        if isinstance(item, BinaryContent):
                            new_content.append(OMITTED_MEDIA_PLACEHOLDER)
                            content_changed = True
                        elif isinstance(item, str) and _is_snapshot_or_profile_part(item):
                            new_content.append(OMITTED_SNAPSHOT_PLACEHOLDER)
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
    """Run a Mini Health Coach interaction with pre-injected profile/today snapshot and sanitized memory."""
    coach = agent or create_coach_agent(deps.llm_config, language=deps.language)

    raw_history = await deps.db.get_coach_messages_json(deps.telegram_user_id)
    history = (
        ModelMessagesTypeAdapter.validate_json(raw_history.encode("utf-8")) if raw_history else None
    )

    now_local = datetime.now(deps.tz)
    profile = await deps.db.get_user_profile(deps.telegram_user_id)

    parts: list[str | BinaryContent] = [
        f"[Time context: {now_local.isoformat()}]",
        f"{PROFILE_CONTEXT_PREFIX} {_format_profile_for_prompt(profile)}]",
    ]

    try:
        today_summary = await get_daily_summary(
            deps.gh_client,
            target_date=now_local.date(),
            tz=deps.tz,
            include_meal_details=True,
            include_body_lookback=True,
        )
        parts.append(
            f"{HEALTH_SNAPSHOT_PREFIX} ({now_local.date().isoformat()})]: "
            f"{today_summary.model_dump_json(exclude_none=True)}"
        )
    except GoogleHealthAuthError as exc:
        parts.append(f"{HEALTH_SNAPSHOT_PREFIX}]: AUTHENTICATION REQUIRED ({exc})")
    except Exception as exc:
        logger.warning("Failed to pre-fetch today's Google Health snapshot for Coach: %s", exc)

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
    *,
    preloaded_summary: WeeklyHealthSummary | None = None,
    agent: Agent[CoachDeps, str] | None = None,
) -> str:
    """Generate a 7-day weekly summary in a single LLM request using pre-loaded data."""
    tz = deps.tz
    end_d = datetime.now(tz).date()
    start_d = end_d - timedelta(days=6)

    profile = await deps.db.get_user_profile(deps.telegram_user_id)
    summary = preloaded_summary or await get_health_range_summary(
        deps.gh_client,
        start_date=start_d,
        end_date=end_d,
        tz=tz,
        include_meal_details=False,
        include_body_lookback=True,
    )

    prompt = (
        f"Generate my weekly health summary from {start_d.isoformat()} to {end_d.isoformat()}.\n"
        f"{PROFILE_CONTEXT_PREFIX} {_format_profile_for_prompt(profile)}]\n"
        f"Real 7-day Google Health data JSON:\n{summary.model_dump_json(exclude_none=True)}\n\n"
        "Highlight trends in nutrition (calories, protein, and calorie balance vs. total burn when present), "
        "hydration, activity (steps, active zone minutes, workouts), sleep, and body composition & recovery "
        "(weight, body fat, resting HR, HRV, VO2 max when present), then give 2 to 3 practical, realistic "
        "suggestions for next week."
    )

    if agent is not None:
        result = await agent.run(prompt, deps=deps)
        return result.output

    summary_agent: Agent[None, str] = Agent(
        model=build_model(deps.llm_config, role=ModelRole.COACH),
        output_type=str,
        system_prompt=build_coach_system_prompt(deps.language),
        retries=2,
    )
    result = await summary_agent.run(prompt)
    return result.output
