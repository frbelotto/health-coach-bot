import io
import logging
from datetime import datetime

from pydantic import ValidationError
from pydantic_ai import Agent, BinaryContent, ModelRetry, RunContext
from pydantic_ai.messages import ModelMessagesTypeAdapter
lazy from PIL import Image, ImageOps

from app.ai.factory import ModelRole, build_model
from app.ai.history import strip_system_prompt_parts
from app.ai.models import MealAnalysisResult
from app.ai.personas import CoachBehaviorConfig
from app.ai.prompts import build_analyzer_system_prompt
from app.ai.runner import run_agent_with_timeout
from app.llm_types import UserLLMConfig
from app.observability import TelemetryEventType

logger = logging.getLogger(__name__)
_ANALYZER_RETRIES = 2
_ANALYZER_TIMEOUT_SECONDS = 90.0


def optimize_image_bytes(raw_bytes: bytes, max_side: int = 1280, quality: int = 85) -> bytes:
    """Resize and normalize EXIF orientation of photos to save tokens."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        transposed = ImageOps.exif_transpose(img)
        try:
            rgb = transposed.convert("RGB") if transposed.mode != "RGB" else transposed
            try:
                rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                rgb.save(out, format="JPEG", quality=quality, optimize=True)
                return out.getvalue()
            finally:
                if rgb is not transposed:
                    rgb.close()
        finally:
            if transposed is not img:
                transposed.close()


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


def _summarize_meal_output(result: MealAnalysisResult) -> str:
    """Format a compact, content-safe summary of a meal analysis for RAM diagnostics."""
    total_kcal = round(sum(item.calories_kcal for item in result.items))
    parts = [
        f"title={result.summary_title}",
        f"items={len(result.items)}",
        f"kcal={total_kcal}",
    ]
    if result.hydration:
        total_ml = round(sum(h.milliliters for h in result.hydration))
        parts.append(f"hydration_ml={total_ml}")
    if result.coach_tip.strip():
        parts.append(f"tip={result.coach_tip.strip()}")
    return " | ".join(parts)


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
    flow_name_override: TelemetryEventType | str | None = None,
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

    if flow_name_override is not None:
        flow_name: TelemetryEventType | str = flow_name_override
    elif image_bytes:
        flow_name = TelemetryEventType.MEAL_PHOTO
    elif audio_bytes:
        flow_name = TelemetryEventType.MEAL_AUDIO
    else:
        flow_name = TelemetryEventType.MEAL_TEXT

    input_tags: list[str] = []
    if image_bytes:
        input_tags.append("[photo]")
    if audio_bytes:
        input_tags.append("[audio]")
    if caption_or_text:
        input_tags.append(caption_or_text)

    result = await run_agent_with_timeout(
        analyzer,
        parts,
        timeout=_ANALYZER_TIMEOUT_SECONDS,
        owns_agent=agent is None,
        flow_name=flow_name,
        provider=llm_config.provider.value,
        model_name=llm_config.default_model,
        user_input_excerpt=" ".join(input_tags) or None,
        output_excerpt_fn=_summarize_meal_output,
    )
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

    refine_tags: list[str] = []
    if audio_bytes:
        refine_tags.append("[audio]")
    if refinement_text:
        refine_tags.append(refinement_text)

    result = await run_agent_with_timeout(
        analyzer,
        parts,
        timeout=_ANALYZER_TIMEOUT_SECONDS,
        owns_agent=agent is None,
        message_history=history,
        flow_name=TelemetryEventType.MEAL_REFINE,
        provider=llm_config.provider.value,
        model_name=llm_config.default_model,
        user_input_excerpt=" ".join(refine_tags) or None,
        output_excerpt_fn=_summarize_meal_output,
    )
    updated_history_json = result.all_messages_json().decode("utf-8")
    return result.output, updated_history_json
