from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime

from PIL import Image, ImageOps
from pydantic import ValidationError
from pydantic_ai import Agent, BinaryContent, ModelRetry, RunContext
from pydantic_ai.messages import ModelMessagesTypeAdapter

from app.ai.coach import strip_system_prompt_parts
from app.ai.factory import ModelRole, build_model
from app.ai.models import MealAnalysisResult
from app.ai.personas import CoachBehaviorConfig
from app.ai.prompts import build_analyzer_system_prompt
from app.ai.providers import UserLLMConfig
from app.db import RecentCoachTip, UserProfileRecord
from app.google_health.models import DailyHealthSummary

logger = logging.getLogger(__name__)
_ANALYZER_RETRIES = 2
_ANALYZER_TIMEOUT_SECONDS = 90.0


def optimize_image_bytes(raw_bytes: bytes, max_side: int = 1280, quality: int = 85) -> bytes:
    """Resize and normalize EXIF orientation of photos to save tokens."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        elif img.mode == "L":
            img = img.convert("RGB")
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality, optimize=True)
        return out.getvalue()


def format_meal_coach_context(
    profile: UserProfileRecord | None,
    today_summary: DailyHealthSummary | None,
    *,
    recent_7d_nutrition: str | None = None,
    recent_tips: list[RecentCoachTip] | None = None,
) -> str:
    """Build a compact context block with profile, today's totals, and optional 7-day memory."""
    lines: list[str] = []

    if profile and any(
        [
            profile.goal.strip(),
            profile.dietary_preferences.strip(),
            profile.restrictions.strip(),
            profile.routine_and_training.strip(),
            profile.active_plan.strip(),
            profile.notes.strip(),
        ]
    ):
        lines.append("User profile:")
        if profile.goal.strip():
            lines.append(f"- Goal: {profile.goal.strip()}")
        if profile.dietary_preferences.strip():
            lines.append(f"- Dietary preferences: {profile.dietary_preferences.strip()}")
        if profile.restrictions.strip():
            lines.append(f"- Restrictions: {profile.restrictions.strip()}")
        if profile.routine_and_training.strip():
            lines.append(f"- Routine & training: {profile.routine_and_training.strip()}")
        if profile.active_plan.strip():
            lines.append(f"- Active plan & daily targets: {profile.active_plan.strip()}")
        if profile.notes.strip():
            lines.append(f"- Coach notes: {profile.notes.strip()}")

    if today_summary is not None:
        lines.append(
            f"Today so far ({today_summary.day.isoformat()}) before this entry: "
            f"{today_summary.calories_consumed_kcal:.0f} kcal consumed | "
            f"P:{today_summary.protein_grams:.1f}g C:{today_summary.carbs_grams:.1f}g "
            f"F:{today_summary.fat_grams:.1f}g Fiber:{today_summary.fiber_grams:.1f}g | "
            f"Water: {today_summary.hydration_ml:.0f} ml"
        )
        if today_summary.total_calories_kcal > 0:
            lines.append(
                f"- Total energy burned today so far: {today_summary.total_calories_kcal:.0f} kcal"
            )
        if today_summary.exercises:
            workout_labels = [
                f"{ex.display_name or ex.exercise_type} ({ex.duration_minutes} min)"
                for ex in today_summary.exercises
            ]
            lines.append(f"- Workouts today: {', '.join(workout_labels)}")

    if recent_7d_nutrition and recent_7d_nutrition.strip():
        lines.append(recent_7d_nutrition.strip())

    if recent_tips:
        lines.append("Recent saved meal coach tips (newest first):")
        for tip in recent_tips[:5]:
            meal_label = f" [{tip.meal_type}]" if tip.meal_type else ""
            lines.append(
                f"- {tip.created_at.date().isoformat()}{meal_label} {tip.summary_text[:50]}: "
                f"{tip.coach_tip}"
            )

    return "\n".join(lines)


def create_analyzer_agent(
    llm_config: UserLLMConfig,
    *,
    language: str = "en-US",
    coach_config: CoachBehaviorConfig | None = None,
) -> Agent[None, MealAnalysisResult]:
    """Create the Pydantic AI agent responsible for meal and hydration analysis."""
    active_language = language.strip() or "en-US"
    agent: Agent[None, MealAnalysisResult] = Agent(
        model=build_model(llm_config, role=ModelRole.DEFAULT),
        output_type=MealAnalysisResult,
        instructions=build_analyzer_system_prompt(active_language, coach_config=coach_config),
        retries=_ANALYZER_RETRIES,
    )

    @agent.output_validator
    def _ensure_coach_tip(ctx: RunContext[None], result: MealAnalysisResult) -> MealAnalysisResult:
        if result.items and not result.coach_tip.strip():
            if ctx.retry < _ANALYZER_RETRIES:
                raise ModelRetry(
                    "`coach_tip` is required whenever `items` is non-empty. "
                    f"Write 1-2 concise, practical sentences in {active_language} "
                    "using the active Coach persona's voice."
                )
            logger.warning(
                "Meal analyzer returned empty coach_tip after %d retries (items=%d, persona=%s)",
                ctx.retry,
                len(result.items),
                coach_config.persona.value if coach_config else "default",
            )
        return result

    return agent


async def analyze_new_meal(
    llm_config: UserLLMConfig,
    *,
    now_local: datetime,
    caption_or_text: str | None = None,
    image_bytes: bytes | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    language: str = "en-US",
    iana_timezone: str = "UTC",
    user_profile_context: str | None = None,
    coach_config: CoachBehaviorConfig | None = None,
    agent: Agent[None, MealAnalysisResult] | None = None,
) -> tuple[MealAnalysisResult, str]:
    """Analyze a new meal (photo/audio/text) and return (result, message_history_json)."""
    analyzer = agent or create_analyzer_agent(
        llm_config, language=language, coach_config=coach_config
    )
    context_header = (
        f"User current local time: {now_local.isoformat()} (timezone: {iana_timezone})."
    )
    parts: list[str | BinaryContent] = [context_header]
    if user_profile_context and user_profile_context.strip():
        parts.append(f"User profile & daily coaching context:\n{user_profile_context.strip()}")
    if caption_or_text:
        parts.append(f"User text/caption: {caption_or_text}")
    if image_bytes:
        parts.append(BinaryContent(data=image_bytes, media_type="image/jpeg"))
    if audio_bytes:
        parts.append(BinaryContent(data=audio_bytes, media_type=audio_media_type))

    if agent is not None:
        result = await asyncio.wait_for(agent.run(parts), timeout=_ANALYZER_TIMEOUT_SECONDS)
    else:
        async with analyzer:
            result = await asyncio.wait_for(analyzer.run(parts), timeout=_ANALYZER_TIMEOUT_SECONDS)
    history_json = result.all_messages_json().decode("utf-8")
    return result.output, history_json


async def refine_meal(
    llm_config: UserLLMConfig,
    *,
    now_local: datetime,
    previous_history_json: str | None,
    current_draft: MealAnalysisResult,
    refinement_text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_media_type: str = "audio/ogg",
    language: str = "en-US",
    iana_timezone: str = "UTC",
    user_profile_context: str | None = None,
    coach_config: CoachBehaviorConfig | None = None,
    agent: Agent[None, MealAnalysisResult] | None = None,
) -> tuple[MealAnalysisResult, str]:
    """Refine an existing meal draft while preserving conversation history and active media."""
    analyzer = agent or create_analyzer_agent(
        llm_config, language=language, coach_config=coach_config
    )
    raw_history = None
    if previous_history_json:
        try:
            raw_history = ModelMessagesTypeAdapter.validate_json(
                previous_history_json.encode("utf-8")
            )
        except ValidationError, ValueError:
            logger.warning("Ignoring corrupt meal draft history JSON during refinement")
    history = (strip_system_prompt_parts(raw_history) or None) if raw_history else None

    parts: list[str | BinaryContent] = [
        (
            f"Current local time: {now_local.isoformat()} ({iana_timezone}). "
            f"Current draft JSON: {current_draft.model_dump_json()}. "
            "Apply the user's requested adjustment while keeping all other details consistent."
        )
    ]
    if user_profile_context and user_profile_context.strip():
        parts.append(f"User profile & daily coaching context:\n{user_profile_context.strip()}")
    if refinement_text:
        parts.append(f"User adjustment: {refinement_text}")
    if audio_bytes:
        parts.append(BinaryContent(data=audio_bytes, media_type=audio_media_type))

    if agent is not None:
        result = await asyncio.wait_for(
            agent.run(parts, message_history=history),
            timeout=_ANALYZER_TIMEOUT_SECONDS,
        )
    else:
        async with analyzer:
            result = await asyncio.wait_for(
                analyzer.run(parts, message_history=history),
                timeout=_ANALYZER_TIMEOUT_SECONDS,
            )
    updated_history_json = result.all_messages_json().decode("utf-8")
    return result.output, updated_history_json
