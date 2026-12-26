"""Pydantic AI Coach agent, Strategy & Reality Check, and tool-free weekly summary."""

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic_ai import Agent, BinaryContent, ModelRetry, RunContext
from pydantic_ai.messages import ModelMessagesTypeAdapter

from app.ai.context import (
    format_30d_strategy_telemetry,
    format_profile_for_prompt,
    format_recent_tips_for_prompt,
)
from app.ai.factory import ModelRole, build_model
from app.ai.history import (
    HEALTH_SNAPSHOT_PREFIX,
    PROFILE_CONTEXT_PREFIX,
    STRATEGY_CONTEXT_PREFIX,
    load_sanitized_history,
    sanitize_history_for_storage,
    trim_history,
)
from app.ai.personas import CoachBehaviorConfig
from app.ai.prompts import build_coach_system_prompt, build_summary_system_prompt
from app.ai.runner import run_agent_with_timeout
from app.config import Settings
from app.db import Database
from app.google_health.models import WeeklyHealthSummary
from app.google_health.queries import get_daily_summary, get_health_range_summary
from app.google_health.scoped import (
    GoogleHealthAPIError,
    GoogleHealthAuthError,
    ScopedGoogleHealthProtocol,
)
from app.llm_types import UserLLMConfig
from app.observability import TelemetryEventType

_COACH_TIMEOUT_SECONDS = 120.0
_SUMMARY_TIMEOUT_SECONDS = 90.0
logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CoachDeps:
    settings: Settings
    llm_config: UserLLMConfig
    db: Database
    gh_client: ScopedGoogleHealthProtocol
    telegram_user_id: int
    language: str = "en-US"
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))
    coach_config: CoachBehaviorConfig = field(default_factory=CoachBehaviorConfig)


def create_coach_agent(
    llm_config: UserLLMConfig,
    *,
    language: str = "en-US",
    coach_config: CoachBehaviorConfig | None = None,
) -> Agent[CoachDeps, str]:
    """Create the Pydantic AI Mini Health Coach agent with Google Health and profile tools."""
    active_language = language.strip() or "en-US"
    agent: Agent[CoachDeps, str] = Agent(
        model=build_model(llm_config, role=ModelRole.COACH),
        deps_type=CoachDeps,
        output_type=str,
        instructions=build_coach_system_prompt(active_language, coach_config=coach_config),
        retries=2,
    )

    @agent.tool
    async def fetch_daily_health_data(ctx: RunContext[CoachDeps], date_iso: str = "") -> str:
        """Query real Google Health data for a specific day (YYYY-MM-DD). Uses today if empty."""
        tz = ctx.deps.tz
        cleaned_date = date_iso.strip()
        if cleaned_date:
            try:
                target = date.fromisoformat(cleaned_date)
            except ValueError as exc:
                raise ModelRetry(
                    "Provide date_iso in YYYY-MM-DD format or empty string for today."
                ) from exc
        else:
            target = datetime.now(tz).date()
        try:
            summary = await get_daily_summary(ctx.deps.gh_client, target_date=target, tz=tz)
        except GoogleHealthAuthError as exc:
            return f"AUTHENTICATION REQUIRED: {exc}"
        except GoogleHealthAPIError as exc:
            return f"GOOGLE HEALTH API UNAVAILABLE: {exc}"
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
        except GoogleHealthAPIError as exc:
            return f"GOOGLE HEALTH API UNAVAILABLE: {exc}"
        return summary.model_dump_json(exclude_none=True)

    @agent.tool
    async def get_user_profile_context(ctx: RunContext[CoachDeps]) -> str:
        """Read the user's optional profile (goal, dietary preferences, and restrictions)."""
        profile = await ctx.deps.db.get_user_profile(ctx.deps.telegram_user_id)
        return format_profile_for_prompt(profile)

    @agent.tool
    async def update_user_profile_context(
        ctx: RunContext[CoachDeps],
        goal: str | None = None,
        dietary_preferences: str | None = None,
        restrictions: str | None = None,
        notes: str | None = None,
        routine_and_training: str | None = None,
        active_plan: str | None = None,
    ) -> str:
        """Update the user's personal profile in SQLite (goal, preferences, restrictions, notes, routine, or active plan)."""
        updated = await ctx.deps.db.upsert_user_profile(
            ctx.deps.telegram_user_id,
            goal=goal,
            dietary_preferences=dietary_preferences,
            restrictions=restrictions,
            notes=notes,
            routine_and_training=routine_and_training,
            active_plan=active_plan,
        )
        return (
            "Profile updated successfully: "
            f"Goal={updated.goal}, Preferences={updated.dietary_preferences}, "
            f"Restrictions={updated.restrictions}, Routine={updated.routine_and_training}, "
            f"ActivePlan={updated.active_plan}, Notes={updated.notes}"
        )

    return agent


async def _run_coach_turn(
    deps: CoachDeps,
    parts: list[str | BinaryContent],
    *,
    agent: Agent[CoachDeps, str] | None = None,
    flow_name: TelemetryEventType | str = TelemetryEventType.COACH_CHAT,
    user_input_excerpt: str | None = None,
) -> str:
    """Execute a single Coach agent turn with loaded history and persist sanitized memory."""
    coach = agent or create_coach_agent(
        deps.llm_config, language=deps.language, coach_config=deps.coach_config
    )
    raw_history = await deps.db.get_coach_messages_json(deps.telegram_user_id)
    history = load_sanitized_history(raw_history)

    result = await run_agent_with_timeout(
        coach,
        parts,
        timeout=_COACH_TIMEOUT_SECONDS,
        owns_agent=agent is None,
        deps=deps,
        message_history=history,
        flow_name=flow_name,
        provider=deps.llm_config.provider.value,
        model_name=deps.llm_config.coach_model,
        user_input_excerpt=user_input_excerpt,
    )
    trimmed = trim_history(result.all_messages(), deps.settings.coach_history_limit)
    sanitized = sanitize_history_for_storage(trimmed)
    serialized = ModelMessagesTypeAdapter.dump_json(sanitized).decode("utf-8")
    await deps.db.save_coach_messages_json(deps.telegram_user_id, serialized)
    return result.output


async def run_coach_chat(
    deps: CoachDeps,
    *,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    agent: Agent[CoachDeps, str] | None = None,
) -> str:
    """Run a Mini Health Coach interaction with pre-injected profile/today snapshot and sanitized memory."""
    now_local = datetime.now(deps.tz)
    profile = await deps.db.get_user_profile(deps.telegram_user_id)

    parts: list[str | BinaryContent] = [
        f"[Time context: {now_local.isoformat()}]",
        f"{PROFILE_CONTEXT_PREFIX} {format_profile_for_prompt(profile)}]",
    ]
    if deps.coach_config.history_feedback_enabled:
        recent_tips = await deps.db.get_recent_coach_tips(
            deps.telegram_user_id, limit=5, within_days=7
        )
        if recent_tips:
            parts.append(format_recent_tips_for_prompt(recent_tips))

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
    except GoogleHealthAPIError as exc:
        logger.warning("Failed to pre-fetch today's Google Health snapshot for Coach: %s", exc)

    if text:
        parts.append(text)
    if audio_bytes:
        parts.append(BinaryContent(data=audio_bytes, media_type=audio_media_type))

    chat_tags: list[str] = []
    if audio_bytes:
        chat_tags.append("[audio]")
    if text:
        chat_tags.append(text)

    return await _run_coach_turn(
        deps,
        parts,
        agent=agent,
        flow_name=TelemetryEventType.COACH_CHAT,
        user_input_excerpt=" ".join(chat_tags) or None,
    )


async def run_strategy_reality_check(
    deps: CoachDeps,
    *,
    agent: Agent[CoachDeps, str] | None = None,
) -> str:
    """Run an on-demand 30-day Strategy & Reality Check inside Coach chat memory."""
    now_local = datetime.now(deps.tz)
    end_d = now_local.date()
    start_d = end_d - timedelta(days=29)
    profile = await deps.db.get_user_profile(deps.telegram_user_id)

    try:
        range_summary = await get_health_range_summary(
            deps.gh_client,
            start_date=start_d,
            end_date=end_d,
            tz=deps.tz,
            include_meal_details=False,
            include_body_lookback=True,
        )
        telemetry_block = format_30d_strategy_telemetry(range_summary)
    except GoogleHealthAuthError as exc:
        telemetry_block = f"{STRATEGY_CONTEXT_PREFIX} AUTHENTICATION REQUIRED ({exc})]"
    except GoogleHealthAPIError as exc:
        logger.warning("Failed to fetch 30-day Google Health telemetry for Strategy: %s", exc)
        telemetry_block = f"{STRATEGY_CONTEXT_PREFIX} UNAVAILABLE (proceed using profile only)]"

    parts: list[str | BinaryContent] = [
        f"[Time context: {now_local.isoformat()}]",
        f"{PROFILE_CONTEXT_PREFIX} {format_profile_for_prompt(profile)}]",
        telemetry_block,
        (
            "User tapped Strategy & Plan in /profile. Perform an 80/20 Strategy & Reality Check:\n"
            "1. If goal, timeline, or training routine/availability is missing, ask 1-2 concise clarifying questions first.\n"
            "2. Otherwise, give an honest, evidence-based reality check comparing their goal and constraints against the 30-day Google Health telemetry (or state clearly if Google Health is not connected yet).\n"
            "3. Propose concrete daily nutrition + exercise targets (1-2 compact lines) and ask the user to confirm in chat before saving to `active_plan` via `update_user_profile_context`."
        ),
    ]

    return await _run_coach_turn(
        deps,
        parts,
        agent=agent,
        flow_name=TelemetryEventType.STRATEGY_PLAN,
        user_input_excerpt="[strategy_reality_check]",
    )


async def generate_weekly_summary_text(
    deps: CoachDeps,
    *,
    preloaded_summary: WeeklyHealthSummary | None = None,
    agent: Agent[None, str] | None = None,
) -> str:
    """Generate a 7-day weekly summary using a tool-free Agent[None, str] and pre-loaded data."""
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

    plan_instruction = (
        " Also evaluate adherence against their `Active Plan` daily targets."
        if profile and profile.active_plan.strip()
        else ""
    )
    prompt = (
        f"Generate my weekly health summary from {start_d.isoformat()} to {end_d.isoformat()}.\n"
        f"{PROFILE_CONTEXT_PREFIX} {format_profile_for_prompt(profile)}]\n"
        f"Real 7-day Google Health data JSON:\n{summary.model_dump_json(exclude_none=True)}\n\n"
        "Highlight trends in nutrition (calories, protein, and calorie balance vs. total burn when present), "
        "hydration, activity (steps, active zone minutes, workouts), sleep, and body composition & recovery "
        "(weight, body fat, resting HR, HRV, VO2 max when present), then give 2 to 3 practical, realistic "
        f"suggestions for next week.{plan_instruction}"
    )

    summary_agent: Agent[None, str] = agent or Agent(
        model=build_model(deps.llm_config, role=ModelRole.COACH),
        output_type=str,
        instructions=build_summary_system_prompt(deps.language, coach_config=deps.coach_config),
        retries=2,
    )
    result = await run_agent_with_timeout(
        summary_agent,
        prompt,
        timeout=_SUMMARY_TIMEOUT_SECONDS,
        owns_agent=agent is None,
        flow_name=TelemetryEventType.WEEKLY_SUMMARY,
        provider=deps.llm_config.provider.value,
        model_name=deps.llm_config.coach_model,
        user_input_excerpt=f"weekly_summary:{start_d.isoformat()}..{end_d.isoformat()}",
    )
    return result.output
