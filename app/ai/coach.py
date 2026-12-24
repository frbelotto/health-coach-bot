from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from pydantic_ai import Agent, BinaryContent, ModelRetry, RunContext
from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelRequestPart,
    RetryPromptPart,
    SystemPromptPart,
    ToolReturnPart,
    UserContent,
    UserPromptPart,
)

from app.ai.factory import ModelRole, build_model
from app.ai.personas import CoachBehaviorConfig
from app.ai.prompts import build_coach_system_prompt
from app.ai.providers import UserLLMConfig
from app.config import Settings
from app.db import Database, RecentCoachTip, UserProfileRecord
from app.google_health.client import (
    GoogleHealthAuthError,
    GoogleHealthClient,
    ScopedGoogleHealthClient,
)
from app.google_health.models import WeeklyHealthSummary
from app.google_health.queries import get_daily_summary, get_health_range_summary

OMITTED_MEDIA_PLACEHOLDER = "[Audio/media attachment omitted from history]"
OMITTED_SNAPSHOT_PLACEHOLDER = "[Previous Google Health snapshot omitted from history]"
OMITTED_TOOL_RETURN_PLACEHOLDER = "[Previous tool payload omitted from history]"
HEALTH_SNAPSHOT_PREFIX = "[Today's Google Health snapshot"
PROFILE_CONTEXT_PREFIX = "[User profile context:"
RECENT_TIPS_PREFIX = "[Recent saved meal coach tips:"
STRATEGY_CONTEXT_PREFIX = "[30-Day Strategy Telemetry:"
_COACH_TIMEOUT_SECONDS = 120.0
_SUMMARY_TIMEOUT_SECONDS = 90.0
_MAX_STORED_TOOL_RETURN_CHARS = 1000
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
    coach_config: CoachBehaviorConfig = field(default_factory=CoachBehaviorConfig)


def _format_profile_for_prompt(profile: UserProfileRecord | None) -> str:
    if not profile:
        return "No personal profile configured yet."
    return (
        f"Goal: {profile.goal or 'not set'} | "
        f"Preferences: {profile.dietary_preferences or 'not set'} | "
        f"Restrictions: {profile.restrictions or 'none'} | "
        f"Routine & Training: {profile.routine_and_training or 'not set'} | "
        f"Active Plan: {profile.active_plan or 'not set'} | "
        f"Notes: {profile.notes or '-'}"
    )


def _format_recent_tips_for_prompt(tips: list[RecentCoachTip]) -> str:
    lines = [f"{RECENT_TIPS_PREFIX}"]
    for tip in tips:
        meal_label = f" [{tip.meal_type}]" if tip.meal_type else ""
        lines.append(
            f"- {tip.created_at.date().isoformat()}{meal_label} {tip.summary_text[:50]}: "
            f"{tip.coach_tip}"
        )
    lines.append("]")
    return "\n".join(lines)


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
        instructions=build_coach_system_prompt(
            active_language, coach_config=coach_config, touchpoint="coach"
        ),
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


def _is_valid_history_start(msg: ModelMessage) -> bool:
    """Return True when a message can safely start a provider conversation history.

    Intent:
        Ensure sliced or sanitized histories never begin with orphaned
        ``ToolReturnPart`` or ``RetryPromptPart`` entries, which cause permanent
        HTTP 400 errors across OpenAI, Anthropic, and Google providers.
    """
    if not isinstance(msg, ModelRequest):
        return False
    has_user_prompt = any(isinstance(part, UserPromptPart) for part in msg.parts)
    has_tool_or_retry = any(
        isinstance(part, (ToolReturnPart, RetryPromptPart)) for part in msg.parts
    )
    return has_user_prompt and not has_tool_or_retry


def _trim_history_start(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Drop leading messages until history starts on a valid standalone user turn."""
    idx = 0
    while idx < len(messages) and not _is_valid_history_start(messages[idx]):
        idx += 1
    return messages[idx:]


def _trim_history(messages: list[ModelMessage], limit: int) -> list[ModelMessage]:
    """Keep only the last N messages while ensuring history starts on a valid user request."""
    if len(messages) <= limit:
        return _trim_history_start(messages)
    return _trim_history_start(messages[-limit:])


def _is_snapshot_or_profile_part(text: str) -> bool:
    return (
        text.startswith(HEALTH_SNAPSHOT_PREFIX)
        or text.startswith(PROFILE_CONTEXT_PREFIX)
        or text.startswith(RECENT_TIPS_PREFIX)
        or text.startswith(STRATEGY_CONTEXT_PREFIX)
    )


def strip_system_prompt_parts(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Remove persisted SystemPromptPart entries so dynamic agent instructions always apply.

    Intent:
        Preserve backward compatibility with SQLite histories created when agents
        used static ``system_prompt=`` while ensuring persona/toggle edits take
        effect immediately without duplicate or stale system prompts.
    """
    cleaned: list[ModelMessage] = []
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            cleaned.append(msg)
            continue
        new_parts = [part for part in msg.parts if not isinstance(part, SystemPromptPart)]
        if not new_parts:
            continue
        if len(new_parts) != len(msg.parts):
            cleaned.append(replace(msg, parts=new_parts))
        else:
            cleaned.append(msg)
    return _trim_history_start(cleaned)


def _load_sanitized_history(raw_history: str | None) -> list[ModelMessage] | None:
    """Deserialize persisted coach history JSON safely, recovering from corrupt payloads."""
    if not raw_history:
        return None
    try:
        parsed_history = ModelMessagesTypeAdapter.validate_json(raw_history.encode("utf-8"))
    except ValidationError, ValueError:
        logger.warning("Ignoring corrupt coach_messages JSON history from SQLite")
        return None
    return strip_system_prompt_parts(parsed_history) or None


def sanitize_history_for_storage(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Strip SystemPromptPart, BinaryContent, large snapshots, and oversized tool payloads."""
    sanitized: list[ModelMessage] = []
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            sanitized.append(msg)
            continue

        new_parts: list[ModelRequestPart] = []
        parts_changed = False
        for part in msg.parts:
            if isinstance(part, SystemPromptPart):
                parts_changed = True
                continue
            if isinstance(part, ToolReturnPart):
                if len(str(part.content)) > _MAX_STORED_TOOL_RETURN_CHARS:
                    new_parts.append(replace(part, content=OMITTED_TOOL_RETURN_PLACEHOLDER))
                    parts_changed = True
                else:
                    new_parts.append(part)
                continue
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

        if not new_parts:
            continue
        if parts_changed:
            sanitized.append(replace(msg, parts=new_parts))
        else:
            sanitized.append(msg)

    return _trim_history_start(sanitized)


async def run_coach_chat(
    deps: CoachDeps,
    *,
    text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    agent: Agent[CoachDeps, str] | None = None,
) -> str:
    """Run a Mini Health Coach interaction with pre-injected profile/today snapshot and sanitized memory."""
    coach = agent or create_coach_agent(
        deps.llm_config, language=deps.language, coach_config=deps.coach_config
    )

    raw_history = await deps.db.get_coach_messages_json(deps.telegram_user_id)
    history = _load_sanitized_history(raw_history)

    now_local = datetime.now(deps.tz)
    profile = await deps.db.get_user_profile(deps.telegram_user_id)

    parts: list[str | BinaryContent] = [
        f"[Time context: {now_local.isoformat()}]",
        f"{PROFILE_CONTEXT_PREFIX} {_format_profile_for_prompt(profile)}]",
    ]
    if deps.coach_config.history_feedback_enabled:
        recent_tips = await deps.db.get_recent_coach_tips(
            deps.telegram_user_id, limit=5, within_days=7
        )
        if recent_tips:
            parts.append(_format_recent_tips_for_prompt(recent_tips))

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

    if agent is not None:
        result = await asyncio.wait_for(
            coach.run(parts, deps=deps, message_history=history),
            timeout=_COACH_TIMEOUT_SECONDS,
        )
    else:
        async with coach:
            result = await asyncio.wait_for(
                coach.run(parts, deps=deps, message_history=history),
                timeout=_COACH_TIMEOUT_SECONDS,
            )
    trimmed = _trim_history(result.all_messages(), deps.settings.coach_history_limit)
    sanitized = sanitize_history_for_storage(trimmed)
    serialized = ModelMessagesTypeAdapter.dump_json(sanitized).decode("utf-8")
    await deps.db.save_coach_messages_json(deps.telegram_user_id, serialized)
    return result.output


def format_30d_strategy_telemetry(summary: WeeklyHealthSummary) -> str:
    """Compact 30-day Google Health telemetry into a concise digest for Strategy & Reality Check.

    Intent:
        Keep token usage predictable across BYOK providers while grounding
        strategic planning in real 30-day averages, body trends, and workout volume.
    """
    lines = [
        f"{STRATEGY_CONTEXT_PREFIX} ({summary.start_date.isoformat()} to {summary.end_date.isoformat()})",
        (
            f"- Averages: {summary.avg_calories_kcal:.0f} kcal/day | "
            f"Protein: {summary.avg_protein_grams:.1f} g/day | "
            f"Hydration: {summary.avg_hydration_ml:.0f} ml/day | "
            f"Steps: {summary.avg_steps:,}/day"
        ),
        (
            f"- Energy & Sleep: {summary.avg_total_calories_kcal:.0f} kcal burned/day | "
            f"Avg balance: {summary.avg_calorie_balance_kcal if summary.avg_calorie_balance_kcal is not None else 'n/a'} kcal | "
            f"Sleep: {summary.avg_sleep_minutes} min/night | "
            f"AZM: {summary.avg_active_zone_minutes} min/day"
        ),
        (
            f"- Workouts (30d): {summary.total_exercises} sessions "
            f"({summary.total_exercise_minutes} total min)"
        ),
    ]
    if summary.body_snapshot is not None:
        snap = summary.body_snapshot
        body_parts: list[str] = []
        if snap.latest_weight_kg is not None:
            body_parts.append(f"Weight={snap.latest_weight_kg:.1f}kg")
        if snap.weight_7d_avg_kg is not None:
            body_parts.append(f"7d_avg={snap.weight_7d_avg_kg:.1f}kg")
        if snap.weight_30d_delta_kg is not None:
            body_parts.append(f"30d_delta={snap.weight_30d_delta_kg:+.2f}kg")
        if snap.latest_body_fat_pct is not None:
            body_parts.append(f"BodyFat={snap.latest_body_fat_pct:.1f}%")
        if snap.bmi is not None:
            body_parts.append(f"BMI={snap.bmi:.1f}")
        if snap.latest_vo2_max is not None:
            body_parts.append(f"VO2max={snap.latest_vo2_max:.1f}")
        if body_parts:
            lines.append(f"- Body & Fitness: {', '.join(body_parts)}")
    if summary.avg_resting_heart_rate_bpm is not None or summary.avg_hrv_ms is not None:
        lines.append(
            f"- Recovery: RHR={summary.avg_resting_heart_rate_bpm or 'n/a'} bpm | "
            f"HRV={summary.avg_hrv_ms or 'n/a'} ms"
        )
    lines.append("]")
    return "\n".join(lines)


async def run_strategy_reality_check(
    deps: CoachDeps,
    *,
    agent: Agent[CoachDeps, str] | None = None,
) -> str:
    """Run an on-demand 30-day Strategy & Reality Check inside Coach chat memory.

    Intent:
        Evaluate the user's goal, timeline, and training budget against 30 days
        of real Google Health metrics and propose concrete daily targets for
        conversational confirmation before saving ``active_plan``.

    Constraints:
        - Degrades gracefully when Google Health is disconnected or returns auth errors.
        - Persists sanitized ``coach_messages`` so follow-up confirmation works seamlessly.
    """
    coach = agent or create_coach_agent(
        deps.llm_config, language=deps.language, coach_config=deps.coach_config
    )

    raw_history = await deps.db.get_coach_messages_json(deps.telegram_user_id)
    history = _load_sanitized_history(raw_history)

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
    except Exception as exc:
        logger.warning("Failed to fetch 30-day Google Health telemetry for Strategy: %s", exc)
        telemetry_block = f"{STRATEGY_CONTEXT_PREFIX} UNAVAILABLE (proceed using profile only)]"

    parts: list[str | BinaryContent] = [
        f"[Time context: {now_local.isoformat()}]",
        f"{PROFILE_CONTEXT_PREFIX} {_format_profile_for_prompt(profile)}]",
        telemetry_block,
        (
            "User tapped Strategy & Plan in /profile. Perform an 80/20 Strategy & Reality Check:\n"
            "1. If goal, timeline, or training routine/availability is missing, ask 1-2 concise clarifying questions first.\n"
            "2. Otherwise, give an honest, evidence-based reality check comparing their goal and constraints against the 30-day Google Health telemetry (or state clearly if Google Health is not connected yet).\n"
            "3. Propose concrete daily nutrition + exercise targets (1-2 compact lines) and ask the user to confirm in chat before saving to `active_plan` via `update_user_profile_context`."
        ),
    ]

    if agent is not None:
        result = await asyncio.wait_for(
            coach.run(parts, deps=deps, message_history=history),
            timeout=_COACH_TIMEOUT_SECONDS,
        )
    else:
        async with coach:
            result = await asyncio.wait_for(
                coach.run(parts, deps=deps, message_history=history),
                timeout=_COACH_TIMEOUT_SECONDS,
            )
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

    plan_instruction = (
        " Also evaluate adherence against their `Active Plan` daily targets."
        if profile and profile.active_plan.strip()
        else ""
    )
    prompt = (
        f"Generate my weekly health summary from {start_d.isoformat()} to {end_d.isoformat()}.\n"
        f"{PROFILE_CONTEXT_PREFIX} {_format_profile_for_prompt(profile)}]\n"
        f"Real 7-day Google Health data JSON:\n{summary.model_dump_json(exclude_none=True)}\n\n"
        "Highlight trends in nutrition (calories, protein, and calorie balance vs. total burn when present), "
        "hydration, activity (steps, active zone minutes, workouts), sleep, and body composition & recovery "
        "(weight, body fat, resting HR, HRV, VO2 max when present), then give 2 to 3 practical, realistic "
        f"suggestions for next week.{plan_instruction}"
    )

    if agent is not None:
        result = await asyncio.wait_for(
            agent.run(prompt, deps=deps), timeout=_SUMMARY_TIMEOUT_SECONDS
        )
        return result.output

    summary_agent: Agent[None, str] = Agent(
        model=build_model(deps.llm_config, role=ModelRole.COACH),
        output_type=str,
        instructions=build_coach_system_prompt(
            deps.language, coach_config=deps.coach_config, touchpoint="summary"
        ),
        retries=2,
    )
    async with summary_agent:
        result = await asyncio.wait_for(summary_agent.run(prompt), timeout=_SUMMARY_TIMEOUT_SECONDS)
    return result.output
